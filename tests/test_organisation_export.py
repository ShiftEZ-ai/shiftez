"""Organisation recovery using the real schema, envelope and audit writer."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import bind_organisation
from apps.api.errors import Problem
from apps.api.services import organisation_export as recovery
from apps.api.settings import Settings, env_alias_names
from packages.contracts import tenancy
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE
from packages.domain.time import now

from .test_postgres_roles import runtime  # noqa: F401


@pytest.fixture
def settings(monkeypatch):
    key, legacy = env_alias_names("DATA_KEY")
    for name in (key, legacy):
        monkeypatch.delenv(name + "_FILE", raising=False)
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, bytes(range(32)).hex())
    return Settings.from_env()


def _actor(h, *, organisation=None, department=None, role="operator"):
    return Actor(h.seed["identities"]["admin"], department or h.seed["department_id"],
                 organisation or h.seed["organisation_id"], "Synthetic", frozenset({role}), None, m.uid())


def _source(engine, actor, settings):
    # Model a lost tenant with a rollback. Its pre-existing platform identity
    # and the neighbouring organisation remain live throughout the drill.
    with Session(engine) as db:
        bind_organisation(db, actor.organisation_id)
        db.add(m.Organisation(id=actor.organisation_id, name="Recovered"))
        db.flush()
        db.add(m.Department(id=actor.department_id, organisation_id=actor.organisation_id, name="Clinic"))
        db.flush()
        db.add(m.Person(organisation_id=actor.organisation_id, display_name="Synthetic member"))
        db.add(m.RoleBinding(identity_id=actor.identity_id, department_id=actor.department_id,
                             role=INSTALLATION_ADMIN_ROLE, starts_on=now().date()))
        db.add(m.Session(department_id=actor.department_id, identity_id=actor.identity_id,
                         token_hash=m.uid(), csrf_hash=m.uid(), expires_at=now() + timedelta(days=1),
                         oidc_id_token="synthetic-private-id"))
        db.add(m.CommandReceipt(department_id=actor.department_id, actor_id=actor.identity_id,
                                command_kind="organisation.export", key=m.uid(), payload_hash=m.uid(),
                                required_roles=[INSTALLATION_ADMIN_ROLE], result={"envelope": "prior-export"}))
        db.add(m.AiProviderProfile(department_id=actor.department_id, created_by=actor.identity_id,
                                   kind="openai_chat", name="Test", model="test", base_url="https://example.invalid",
                                   enabled=True, key_ciphertext="synthetic-private-key", key_saved_at=now()))
        db.flush()
        path = actor.organisation_id + "/reports/one.csv"
        artifact = recovery.create_export_artifact(db, actor, settings, files=[(path, b"synthetic-file")])
        content = recovery.open_export_artifact(db, actor, settings, artifact)
        assert set(content["tables"]) == {key for key, item in tenancy.TABLES.items()
                                          if item.owner.kind == "organisation"}
        assert content["tables"]["people"]["count"] == 1
        assert content["tables"]["role_bindings"]["count"] == 1
        assert content["tables"]["sessions"]["rows"] == content["tables"]["command_receipts"]["rows"] == []
        assert "synthetic-private" not in repr(content) and "prior-export" not in repr(content)
        profile, = content["tables"]["ai_provider_profiles"]["rows"]
        assert profile["key_ciphertext"] is profile["key_saved_at"] is None and not profile["enabled"]
        assert "Synthetic member" not in repr(artifact) and "synthetic-file" not in repr(artifact)
        assert [event.action for event in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.department_id == actor.department_id).order_by(m.AuditEvent.seq))] == [
                "organisation.export", "organisation.export.read"]
        return artifact, content


def _neighbour(engine, actor):
    with Session(engine) as db:
        bind_organisation(db, actor.organisation_id)
        snapshot = recovery._snapshot(db, actor.organisation_id, (), readback=True)
        assert snapshot["tables"]["people"]["count"] > 0
        return recovery._digest(snapshot)


@pytest.mark.postgres
def test_operator_restore_beside_active_tenant_under_runtime_role(runtime, settings):  # noqa: F811
    engine = runtime.app.state.engine
    operator = _actor(runtime)
    source = _actor(runtime, organisation=m.uid(), department=m.uid(), role=INSTALLATION_ADMIN_ROLE)
    before = _neighbour(engine, operator)
    artifact, content = _source(engine, source, settings)
    assert operator.organisation_id not in repr(content)
    target = m.uid()
    with Session(engine) as db, db.begin():
        assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
        result = recovery.restore_organisation(db, operator, settings, artifact, target_organisation_id=target)
    assert result["readback_content_sha256"] == artifact["content_sha256"]
    assert result["files"] == {target + "/reports/one.csv": b"synthetic-file"}
    assert result["table_counts"] == {name: part["count"] for name, part in content["tables"].items()}
    with Session(engine) as db:
        bind_organisation(db, target)
        assert db.get(m.Department, source.department_id).organisation_id == target
        assert db.scalar(select(m.AiProviderProfile.enabled).where(
            m.AiProviderProfile.department_id == source.department_id)) is False
        assert db.scalar(select(m.Person.display_name).where(m.Person.organisation_id == target)) == "Synthetic member"
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.department_id == source.department_id)).one()
        assert (event.actor_id, event.action, event.target_id) == (operator.identity_id, "organisation.restore", target)
        assert event.detail == {key: artifact[key] for key in ("artifact_id", "expires_at", "content_sha256")}
    assert _neighbour(engine, operator) == before


def test_same_tenant_restore_refuses_overwrite_and_cross_tenant_access(h, settings):
    engine = h.app.state.engine
    actor = _actor(h, organisation=m.uid(), department=m.uid(), role=INSTALLATION_ADMIN_ROLE)
    artifact, _ = _source(engine, actor, settings)
    admin = _actor(h, role=INSTALLATION_ADMIN_ROLE)
    with Session(engine) as db:
        with pytest.raises(ValueError, match="another organisation"):
            recovery.open_export_artifact(db, admin, settings, artifact)
        with pytest.raises(ValueError, match="another organisation"):
            recovery.restore_organisation(db, admin, settings, artifact)
        with pytest.raises(Problem, match="role"):
            recovery.restore_organisation(db, actor, settings, artifact, target_organisation_id=m.uid())
    with Session(engine) as db, db.begin():
        result = recovery.restore_organisation(db, actor, settings, artifact)
        assert result["readback_content_sha256"] == artifact["content_sha256"]
        assert result["files"] == {actor.organisation_id + "/reports/one.csv": b"synthetic-file"}
    with Session(engine) as db:
        with pytest.raises(ValueError, match="already exists"):
            recovery.restore_organisation(db, actor, settings, artifact)
        assert db.get(m.Organisation, actor.organisation_id).name == "Recovered"


def test_encryption_access_audit_and_expiry(h, settings, monkeypatch):
    engine = h.app.state.engine
    actor = _actor(h)
    instant = now()
    monkeypatch.setattr(recovery, "now", lambda: instant)
    with Session(engine) as db, db.begin():
        artifact = recovery.create_export_artifact(db, actor, settings, expires_in=timedelta(minutes=5))
        content = recovery.open_export_artifact(db, actor, settings, artifact)
        assert content["organisation_id"] == actor.organisation_id
        assert "identities" not in content["tables"]
        assert "accounts" not in content["tables"]
    with Session(engine) as db:
        for forbidden in (replace(actor, roles=frozenset({"staff"})), replace(actor, roles=frozenset({"admin"})),
                          replace(actor, agent_grant_id=m.uid()), replace(actor, support_grant_id=m.uid())):
            for operation in (recovery.create_export_artifact, recovery.open_export_artifact, recovery.restore_organisation):
                args = () if operation is recovery.create_export_artifact else (artifact,)
                with pytest.raises(Problem) as denied:
                    operation(db, forbidden, settings, *args)
                assert denied.value.code == "FORBIDDEN"
        for field in ("expires_at", "artifact_id", "content_sha256", "organisation_id", "envelope"):
            with pytest.raises(ValueError, match="authenticate"):
                recovery.open_export_artifact(db, actor, settings, {**artifact, field: "invalid"})
        with pytest.raises(ValueError, match="authenticate"):
            recovery.open_export_artifact(db, actor, replace(settings, fmuc_data_key=bytes(32).hex()), artifact)
        instant += timedelta(minutes=5)
        with pytest.raises(ValueError, match="expired"):
            recovery.open_export_artifact(db, actor, settings, artifact)
        with pytest.raises(ValueError, match="authenticate"):
            recovery.open_export_artifact(db, actor, settings, {**artifact, "expires_at": (instant + timedelta(days=1)).isoformat()})
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == actor.organisation_id,
                            m.AuditEvent.action.in_(["organisation.export", "organisation.export.read"]))).all()
        assert sorted(event.action for event in events) == ["organisation.export", "organisation.export.read"]
        assert all(event.detail["artifact_id"] == artifact["artifact_id"] for event in events)


def test_refuse_corruption_foreign_keys_and_missing_tables(h, settings, monkeypatch):
    engine = h.app.state.engine
    actor = _actor(h, organisation=m.uid(), department=m.uid(), role=INSTALLATION_ADMIN_ROLE)
    artifact, original = _source(engine, actor, settings)
    with Session(engine) as db:
        content = deepcopy(original)
        monkeypatch.setattr(recovery, "_open", lambda *_: content)
        content["tables"].pop("people")
        with pytest.raises(ValueError, match="inventory"):
            recovery.restore_organisation(db, actor, settings, artifact)
        content = deepcopy(original)
        part = content["tables"]["role_bindings"]
        part["rows"][0]["department_id"] = h.seed["department_id"]
        with pytest.raises(ValueError, match="Checksum"):
            recovery.restore_organisation(db, actor, settings, artifact)
        part["sha256"] = recovery._digest(part["rows"])
        with pytest.raises(ValueError, match="parent"):
            recovery.restore_organisation(db, actor, settings, artifact)
        content = deepcopy(original)
        next(iter(content["files"].values()))["sha256"] = "wrong"
        with pytest.raises(ValueError, match="File checksum"):
            recovery.restore_organisation(db, actor, settings, artifact)
        content = original
        with pytest.raises(ValueError, match="readback"):
            recovery.restore_organisation(db, actor, settings, {**artifact, "content_sha256": "wrong"})
        assert db.get(m.Organisation, actor.organisation_id) is None
        monkeypatch.delitem(tenancy.TABLES, "people")
        with pytest.raises(ValueError, match="inventory"):
            recovery._inventory()


def test_refuse_unsafe_declared_file_paths():
    for path in ("foreign/name", "self/../name", "self/./name", "self//name", "self/", "self/foo\\bar"):
        with pytest.raises(ValueError, match="file"):
            recovery._files("self", [(path, b"data")])
    with pytest.raises(ValueError, match="duplicate"):
        recovery._files("self", [("self/name", b"one"), ("self/name", b"two")])
