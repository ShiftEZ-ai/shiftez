"""Organisation logical export and restore isolation proof."""

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    func,
    select,
)

from apps.api import commands
from apps.api.errors import Problem
from apps.api.services import organisation_export as export_service
from apps.api.services.organisation_export import (
    _digest,
    export_organisation_bundle,
    open_export_artifact,
    restore_organisation,
)
from packages.contracts import tenancy
from packages.contracts.schemas import Command
from packages.domain.time import now as clock_now


def _schema():
    metadata = MetaData()
    Table("organisations", metadata, Column("id", String, primary_key=True), Column("name", String))
    Table("departments", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False), Column("name", String))
    Table("people", metadata, Column("id", String, primary_key=True),
          Column("organisation_id", ForeignKey("organisations.id"), nullable=False), Column("name", String))
    Table("shifts", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False), Column("label", String))
    Table("memberships", metadata, Column("id", String, primary_key=True),
          Column("department_id", ForeignKey("departments.id"), nullable=False),
          Column("person_id", ForeignKey("people.id"), nullable=False))
    Table("platform_state", metadata, Column("id", Integer, primary_key=True), Column("value", String))
    inventory = {
        "organisations": tenancy.Table(tenancy.Owner("organisation", scope="id")),
        "departments": tenancy.Table(tenancy.DIRECT),
        "people": tenancy.Table(tenancy.DIRECT),
        "shifts": tenancy.Table(tenancy.via("department_id", "departments")),
        "memberships": tenancy.Table(tenancy.via("department_id", "departments")),
        "platform_state": tenancy.Table(tenancy.platform("synthetic platform state")),
    }
    return metadata, inventory


def _reseal(bundle):
    for part in bundle["tables"].values():
        part["sha256"] = _digest(part["rows"])
    bundle["content_sha256"] = _digest({"organisation_id": bundle["organisation_id"],
                                        "tables": bundle["tables"], "files": bundle["files"]})


def test_export_is_organisation_scoped_and_restores_with_readback():
    metadata, inventory = _schema()
    source_engine = create_engine("sqlite://")
    metadata.create_all(source_engine)
    with source_engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), [
            {"id": "org-a", "name": "Synthetic A"}, {"id": "org-b", "name": "Synthetic B"}])
        db.execute(metadata.tables["departments"].insert(), [
            {"id": "dept-a", "organisation_id": "org-a", "name": "A"},
            {"id": "dept-b", "organisation_id": "org-b", "name": "B"}])
        db.execute(metadata.tables["people"].insert(), [
            {"id": "person-a", "organisation_id": "org-a", "name": "Alice"},
            {"id": "person-b", "organisation_id": "org-b", "name": "Bob"}])
        db.execute(metadata.tables["shifts"].insert(), [
            {"id": "shift-a", "department_id": "dept-a", "label": "A duty"},
            {"id": "shift-b", "department_id": "dept-b", "label": "B duty"}])
        db.execute(metadata.tables["memberships"].insert(), [
            {"id": "membership-a", "department_id": "dept-a", "person_id": "person-a"},
            {"id": "membership-b", "department_id": "dept-b", "person_id": "person-b"}])
        db.execute(metadata.tables["platform_state"].insert(), {"id": 1, "value": "shared"})
        before = clock_now()
        bundle = export_organisation_bundle(db, "org-a", metadata=metadata, inventory=inventory,
                                            files=[{"path": "org-a/report.csv", "content": b"synthetic"}])
        after = clock_now()

    assert set(bundle["tables"]) == {"organisations", "departments", "people", "shifts", "memberships"}
    assert bundle["files"][0]["path"] == "org-a/report.csv"
    created_at = datetime.fromisoformat(bundle["created_at"])
    assert before <= created_at <= after
    assert created_at.utcoffset() == timedelta(0)
    assert all("org-b" not in repr(part) and "person-b" not in repr(part) for part in bundle["tables"].values())

    target_engine = create_engine("sqlite://")
    metadata.create_all(target_engine)
    with target_engine.begin() as db:
        forged = deepcopy(bundle)
        forged["tables"]["shifts"]["rows"][0]["department_id"] = "dept-b"
        _reseal(forged)
        with pytest.raises(ValueError, match="in-bundle organisation parent"):
            restore_organisation(db, forged, metadata=metadata, inventory=inventory)
        forged = deepcopy(bundle)
        forged["tables"]["memberships"]["rows"][0]["person_id"] = "person-b"
        _reseal(forged)
        with pytest.raises(ValueError, match="references an organisation row outside the bundle"):
            restore_organisation(db, forged, metadata=metadata, inventory=inventory)
        restored_files = {}
        result = restore_organisation(db, bundle, metadata=metadata, inventory=inventory,
                                      file_writer=restored_files.__setitem__)
        assert result["readback_content_sha256"] == bundle["content_sha256"]
        assert restored_files == {"org-a/report.csv": b"synthetic"}
        for name in ("organisations", "departments", "people", "shifts", "memberships"):
            assert db.scalar(select(func.count()).select_from(metadata.tables[name])) == 1


def test_restore_does_not_touch_a_second_organisation():
    metadata, inventory = _schema()
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    with engine.begin() as db:
        db.execute(metadata.tables["organisations"].insert(), [
            {"id": "org-a", "name": "A"}, {"id": "org-b", "name": "B"}])
        db.execute(metadata.tables["departments"].insert(), {"id": "dept-b", "organisation_id": "org-b", "name": "B"})
        source = export_organisation_bundle(db, "org-b", metadata=metadata, inventory=inventory)
        # A different target id is allowed only when that slot is empty. Existing B remains unchanged.
        with pytest.raises(ValueError):
            restore_organisation(db, source, target_organisation_id="org-b", metadata=metadata, inventory=inventory)
        assert db.scalar(select(metadata.tables["organisations"].c.name).where(
            metadata.tables["organisations"].c.id == "org-b")) == "B"


def test_expired_export_artifact_cannot_be_reopened_by_extending_expiry(monkeypatch):
    bundle = {"format": 1, "organisation_id": "org-a", "created_at": clock_now().isoformat(),
              "tables": {}, "files": []}
    bundle["content_sha256"] = _digest({"organisation_id": bundle["organisation_id"],
                                        "tables": bundle["tables"], "files": bundle["files"]})
    actor = SimpleNamespace(organisation_id="org-a", permits=lambda *_roles: True)
    settings = SimpleNamespace(fmuc_data_key="11" * 32)
    monkeypatch.setattr(export_service, "export_organisation_bundle", lambda *_args, **_kwargs: bundle)
    monkeypatch.setattr(export_service, "_audit", lambda *_args, **_kwargs: None)

    artifact = export_service.create_export_artifact(None, actor, settings, expires_in=timedelta(minutes=5))
    assert open_export_artifact(None, actor, settings, artifact) == bundle
    artifact["expires_at"] = (clock_now() - timedelta(seconds=1)).isoformat()
    # A caller that changes the expired value to a future value must not reopen it.
    artifact["expires_at"] = (clock_now() + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError, match="metadata mismatch"):
        open_export_artifact(None, actor, settings, artifact)


def test_same_organisation_artifact_can_be_opened_and_restored(monkeypatch):
    metadata, inventory = _schema()
    source_engine = create_engine("sqlite://")
    metadata.create_all(source_engine)
    with source_engine.begin() as source_db:
        source_db.execute(metadata.tables["organisations"].insert(), {"id": "org-a", "name": "A"})
        source_db.execute(metadata.tables["departments"].insert(),
                          {"id": "dept-a", "organisation_id": "org-a", "name": "A"})
        bundle = export_organisation_bundle(source_db, "org-a", metadata=metadata, inventory=inventory)

    actor = SimpleNamespace(organisation_id="org-a", permits=lambda *roles: "admin" in roles)
    settings = SimpleNamespace(fmuc_data_key="11" * 32)
    monkeypatch.setattr(export_service, "export_organisation_bundle", lambda *_args, **_kwargs: bundle)
    monkeypatch.setattr(export_service, "_audit", lambda *_args, **_kwargs: None)
    artifact = export_service.create_export_artifact(None, actor, settings)

    target_engine = create_engine("sqlite://")
    metadata.create_all(target_engine)
    with target_engine.begin() as target_db:
        opened = open_export_artifact(target_db, actor, settings, artifact)
        result = restore_organisation(target_db, opened, metadata=metadata, inventory=inventory, actor=actor)
        assert result["organisation_id"] == "org-a"
        assert target_db.scalar(select(metadata.tables["organisations"].c.name)) == "A"


def test_operator_can_open_and_restore_another_organisation_artifact(monkeypatch):
    metadata, inventory = _schema()
    source_engine = create_engine("sqlite://")
    metadata.create_all(source_engine)
    with source_engine.begin() as source_db:
        source_db.execute(metadata.tables["organisations"].insert(), {"id": "org-a", "name": "A"})
        source_db.execute(metadata.tables["departments"].insert(),
                          {"id": "dept-a", "organisation_id": "org-a", "name": "A"})
        bundle = export_organisation_bundle(source_db, "org-a", metadata=metadata, inventory=inventory)

    source_actor = SimpleNamespace(organisation_id="org-a", permits=lambda *roles: "admin" in roles)
    operator = SimpleNamespace(organisation_id="org-b", permits=lambda *roles: "operator" in roles)
    settings = SimpleNamespace(fmuc_data_key="11" * 32)
    monkeypatch.setattr(export_service, "export_organisation_bundle", lambda *_args, **_kwargs: bundle)
    monkeypatch.setattr(export_service, "_audit", lambda *_args, **_kwargs: None)
    artifact = export_service.create_export_artifact(None, source_actor, settings)

    target_engine = create_engine("sqlite://")
    metadata.create_all(target_engine)
    with target_engine.begin() as target_db:
        opened = open_export_artifact(target_db, operator, settings, artifact)
        result = restore_organisation(target_db, opened, target_organisation_id="org-b",
                                      metadata=metadata, inventory=inventory, actor=operator)
        assert result["organisation_id"] == "org-b"
        assert target_db.scalar(select(metadata.tables["organisations"].c.name)) == "A"


def test_non_operator_cannot_open_another_organisation_artifact(monkeypatch):
    bundle = {"format": 1, "organisation_id": "org-a", "created_at": clock_now().isoformat(),
              "tables": {}, "files": []}
    bundle["content_sha256"] = _digest({"organisation_id": bundle["organisation_id"],
                                        "tables": bundle["tables"], "files": bundle["files"]})
    source_actor = SimpleNamespace(organisation_id="org-a", permits=lambda *roles: "admin" in roles)
    other_admin = SimpleNamespace(organisation_id="org-b", permits=lambda *roles: "admin" in roles)
    settings = SimpleNamespace(fmuc_data_key="11" * 32)
    monkeypatch.setattr(export_service, "export_organisation_bundle", lambda *_args, **_kwargs: bundle)
    monkeypatch.setattr(export_service, "_audit", lambda *_args, **_kwargs: None)
    artifact = export_service.create_export_artifact(None, source_actor, settings)

    with pytest.raises(ValueError, match="belongs to another organisation"):
        open_export_artifact(None, other_admin, settings, artifact)


def test_dsar_erasure_uses_server_hold_state_when_payload_claims_no_hold(monkeypatch):
    actor = SimpleNamespace(organisation_id="org-a")
    db = SimpleNamespace(info={})
    command = Command(kind="person.dsar.erase", target_id="00000000-0000-4000-8000-000000000001",
                      payload={"legal_hold": False})
    monkeypatch.setattr(commands, "require_workspace_command", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(export_service, "resolve_person_legal_hold", lambda *_args, **_kwargs: True)
    with pytest.raises(Problem) as caught:
        commands.dispatch(db, actor, command, SimpleNamespace())
    assert caught.value.code == "LEGAL_HOLD"


def test_dsar_erasure_fails_closed_without_verified_server_hold_state(monkeypatch):
    actor = SimpleNamespace(organisation_id="org-a")
    db = SimpleNamespace(info={})
    command = Command(kind="person.dsar.erase", target_id="00000000-0000-4000-8000-000000000001", payload={})
    monkeypatch.setattr(commands, "require_workspace_command", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(export_service, "resolve_person_legal_hold", lambda *_args, **_kwargs: None)
    with pytest.raises(Problem) as caught:
        commands.dispatch(db, actor, command, SimpleNamespace())
    assert caught.value.code == "LEGAL_HOLD_UNAVAILABLE"


def test_resolve_person_legal_hold_fails_closed_when_source_is_unavailable():
    class BrokenDatabase:
        def scalar(self, _query):
            raise RuntimeError("hold provider unavailable")

    actor = SimpleNamespace(organisation_id="org-a")
    assert export_service.resolve_person_legal_hold(BrokenDatabase(), actor, "person-a") is None
