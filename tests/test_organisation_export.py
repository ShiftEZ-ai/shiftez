"""Organisation recovery using the real schema, envelope and audit writer."""
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import JSON, Boolean, Column, Integer, LargeBinary, MetaData, String, Table, select, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor, held_roles, operator_home
from apps.api.db import OrganisationContextError, bind_organisation
from apps.api.errors import Problem
from apps.api.services import organisation_export as recovery
from apps.api.services.hierarchical_settings import resolve, upsert
from apps.api.services.platform_organisations import change_state
from apps.api.settings import Settings
from apps.api.snapshots import domain_snapshot, publication_snapshot
from apps.api.workspace_baselines import capture_draft_baseline
from packages.contracts import tenancy
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE
from packages.domain.time import now
from packages.domain.validation import check_contracts

from .api_command_cases import DATA_KEY_ATTR
from .test_postgres_roles import runtime  # noqa: F401


@pytest.fixture
def settings():
    return Settings(**{DATA_KEY_ATTR: bytes(range(32)).hex()})


def _actor(h, *, organisation=None, department=None, role="operator"):
    return Actor(h.seed["identities"]["admin"], department or h.seed["department_id"],
                 organisation or h.seed["organisation_id"], "Synthetic", frozenset({role}), None, m.uid())


def _source(engine, actor, settings, *, operator=None, published=False):
    # Roll back the lost tenant while keeping the neighbouring organisation and platform identity live.
    org, dept, identity = actor.organisation_id, actor.department_id, actor.identity_id
    with Session(engine) as db:
        bind_organisation(db, org)
        db.add(m.Organisation(id=org, name="Recovered"))
        db.flush()
        db.add(m.Department(id=dept, organisation_id=org, name="Clinic",
                            email_settings={"smtp_enabled": True, "m365_enabled": True}))
        db.flush()
        upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
               setting_key="default_timezone", value="Etc/GMT-2", state="override")
        db.add(m.Person(organisation_id=org, display_name="Synthetic member"))
        db.add(m.AuditEvent(department_id=dept, actor_id=identity,
                            action="department.create", detail={}, reason="Legacy", correlation_id=m.uid()))
        recovery.record_event(db, actor, "department.settings", reason="Current")
        for role, days in ((INSTALLATION_ADMIN_ROLE, -1), ("operator", -1), ("auditor", 7)):
            db.add(m.RoleBinding(identity_id=identity, department_id=dept, role=role, starts_on=now().date() + timedelta(days=days)))
        db.add(m.Session(department_id=dept, identity_id=identity, token_hash=m.uid(), csrf_hash=m.uid(),
                         expires_at=now() + timedelta(days=1), oidc_id_token="synthetic-private-id"))
        db.add(m.CommandReceipt(department_id=dept, actor_id=identity,
                                command_kind="organisation.export", key=m.uid(), payload_hash=m.uid(),
                                required_roles=[INSTALLATION_ADMIN_ROLE], result={"envelope": "prior-export"}))
        db.add(m.SupportGrant(department_id=dept, requested_by=identity, decided_by=identity, decided_at=now(),
                              expires_at=now() + timedelta(hours=1), hours=1, reason="synthetic-private-support"))
        db.add(m.IntegrationCredential(department_id=dept, kind="github_issues", connected_by=identity, repo="synthetic/example",
                                       token_hint="test", token_ciphertext=b"synthetic-private-token"))
        db.add(m.BulkJob(organisation_id=org, department_id=dept, requested_by=identity, idempotency_key=m.uid(), total_items=1,
                         chunk_size=1, total_chunks=1, expires_at=now() + timedelta(days=1),
                         request_payload={"change": "synthetic-private-bulk"}))
        parent, child = m.uid(), m.uid()
        for key, kind, state in ((parent, "announcement", "queued"), (child, "email", "retry")):
            db.add(m.Outbox(id=key, department_id=dept, event_key=m.uid(), kind=kind,
                            state=state, payload={"message": "synthetic-private-send"}))
        db.flush()
        db.add(m.DepartmentContent(department_id=dept, name="News", starts_on=now().date(), sent_outbox_id=parent))
        db.add(m.EmailDelivery(department_id=dept, identity_id=identity, outbox_id=child, source_outbox_id=parent, sender_mode="smtp"))
        db.add(m.AiProviderProfile(department_id=dept, created_by=identity,
                                   kind="openai_chat", name="Test", model="test", base_url="https://example.invalid",
                                   enabled=True, key_ciphertext="synthetic-private-key", key_saved_at=now()))
        db.flush()
        if published:
            start = now().date()
            rota = m.Workspace(department_id=dept, name="Issued", starts_on=start,
                               ends_on=start + timedelta(days=7), created_by=identity, last_edited_by=identity)
            db.add(rota)
            db.flush()
            capture_draft_baseline(db, rota, identity)
            data = domain_snapshot(db, rota)
            db.add(m.Publication(workspace_id=rota.id, department_id=dept, sequence=1,
                                 starts_on=start, ends_on=rota.ends_on, published_by=identity,
                                 validation={"contracts": check_contracts()}, fingerprint=data["fingerprint"],
                                 snapshot=publication_snapshot(db, rota, data=data)))
            rota.status = "published"
            db.flush()
        path = org + "/reports/one.csv"
        artifact = recovery.create_export_artifact(db, actor, settings, files=[(path, b"synthetic-file")])
        content = recovery.open_export_artifact(db, operator or actor, settings, artifact)
        tables = content["tables"]
        assert set(tables) == {key for key, item in tenancy.TABLES.items() if item.owner.kind == "organisation"}
        assert {r["action"]: r["organisation_id"] for r in tables["audit_events"]["rows"]} == {
            "department.create": None, "department.settings": org}
        assert (tables["people"]["count"], tables["role_bindings"]["count"]) == (1, 3)
        for name in ("sessions", "command_receipts", "support_grants", "integration_credentials",
                     "email_deliveries", "bulk_jobs"):
            assert tables[name]["rows"] == []
        assert tables["departments"]["rows"][0]["email_settings"] == {"smtp_enabled": False, "m365_enabled": False}
        assert {row["id"]: row["state"] for row in tables["outbox"]["rows"]} == {parent: "superseded", child: "superseded"}
        assert "synthetic-private" not in repr(content) and "prior-export" not in repr(content)
        profile, = tables["ai_provider_profiles"]["rows"]
        assert profile["key_ciphertext"] is profile["key_saved_at"] is None and not profile["enabled"]
        assert "Synthetic member" not in repr(artifact) and "synthetic-file" not in repr(artifact)
        actions = select(m.AuditEvent.action).where(m.AuditEvent.department_id == dept).order_by(m.AuditEvent.seq)
        assert list(db.scalars(actions)) == [
            "department.create", "department.settings", "organisation.export", "organisation.export.read"]
        return artifact, content


def _neighbour(engine, actor):
    with Session(engine) as db:
        bind_organisation(db, actor.organisation_id)
        snapshot = recovery._snapshot(db, actor.organisation_id, (), readback_as=actor.organisation_id)
        assert snapshot["tables"]["people"]["count"] > 0
        return recovery._digest(snapshot)


@pytest.mark.postgres
def test_operator_restore_beside_active_tenant_under_runtime_role(runtime, settings):  # noqa: F811
    engine, operator = runtime.app.state.engine, _actor(runtime)
    source = _actor(runtime, organisation=m.uid(), department=m.uid(), role=INSTALLATION_ADMIN_ROLE)
    before = _neighbour(engine, operator)
    artifact, content = _source(engine, source, settings, operator=operator)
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
        effective = resolve(db, target, "default_timezone", department_id=source.department_id)
        assert (effective.scope_type, effective.scope_id, effective.value) == ("organisation", target, "Etc/GMT-2")
        assert db.get(m.Department, source.department_id).organisation_id == target
        assert db.scalar(select(m.AiProviderProfile.enabled).filter_by(department_id=source.department_id)) is False
        assert db.scalar(select(m.Person.display_name).where(m.Person.organisation_id == target)) == "Synthetic member"
        assert db.get(m.Organisation, target).paused_at is not None
        announcement = db.scalars(select(m.DepartmentContent).filter_by(department_id=source.department_id)).one()
        assert db.get(m.Outbox, announcement.sent_outbox_id).state == "superseded"
        for model in (m.Session, m.CommandReceipt, m.SupportGrant, m.IntegrationCredential, m.EmailDelivery, m.BulkJob):
            assert db.scalar(select(model.id).where(model.department_id == source.department_id)) is None
        events = db.scalars(select(m.AuditEvent).filter_by(department_id=source.department_id).order_by(m.AuditEvent.seq)).all()
        assert {e.action: e.organisation_id for e in events[:-2]} == {"department.create": None, "department.settings": target}
        assert [event.action for event in events[-2:]] == ["organisation.pause", "organisation.restore"]
        event = events[-1]
        assert (event.actor_id, event.action, event.target_id) == (operator.identity_id, "organisation.restore", target)
        assert event.detail == {key: artifact[key] for key in ("artifact_id", "expires_at", "content_sha256")}
    assert _neighbour(engine, operator) == before


def test_same_tenant_restore_refuses_overwrite_and_cross_tenant_access(h, settings):
    engine = h.app.state.engine
    actor = _actor(h, organisation=m.uid(), department=m.uid(), role=INSTALLATION_ADMIN_ROLE)
    artifact, content = _source(engine, actor, settings)
    admin = _actor(h, role=INSTALLATION_ADMIN_ROLE)
    with Session(engine) as db:
        for operation in (recovery.open_export_artifact, recovery.restore_organisation):
            with pytest.raises(ValueError, match="another organisation"):
                operation(db, admin, settings, artifact)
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
        change_state(db, actor.identity_id, actor.organisation_id, False, "Verified", m.uid())
        db.flush()
        assert operator_home(db, actor.identity_id, now()) is None
        assert held_roles(db, actor.identity_id, actor.department_id, day=now().date() + timedelta(days=8)) == {
            INSTALLATION_ADMIN_ROLE}
        assert {r["role"]: r["revoked"] for r in content["tables"]["role_bindings"]["rows"]} == {
            "operator": True, "auditor": True, INSTALLATION_ADMIN_ROLE: False}


def test_published_recovery_keeps_baseline_readable_and_refuses_remap(h, settings):
    engine, actor = h.app.state.engine, _actor(h, organisation=m.uid(), department=m.uid())
    artifact, content = _source(engine, actor, settings, published=True)
    rota, = content["tables"]["workspaces"]["rows"]
    target = m.uid()
    with Session(engine) as db:
        with pytest.raises(recovery.OrganisationExportError, match="remap"):
            recovery.restore_organisation(db, actor, settings, artifact, target_organisation_id=target)
        assert db.get(m.Organisation, target) is db.get(m.Workspace, rota["id"]) is None
    with Session(engine) as db, db.begin():
        recovery.restore_organisation(db, actor, settings, artifact)
    with Session(engine) as db:
        issued = db.get(m.Workspace, rota["id"])
        assert issued.status == "published"
        data = domain_snapshot(db, issued)
        assert data["organisation"]["id"] == actor.organisation_id
        assert data["baseline"]["snapshot_hash"] == content["tables"]["workspace_baselines"]["rows"][0]["payload_hash"]


def test_outer_rollback_undoes_successful_restore_and_audit(h, settings):
    engine, actor = h.app.state.engine, _actor(h, organisation=m.uid(), department=m.uid())
    target = m.uid()
    artifact, _ = _source(engine, actor, settings)
    audit = select(m.AuditEvent.action, m.AuditEvent.organisation_id).where(m.AuditEvent.department_id == actor.department_id)
    with engine.connect() as connection, Session(connection) as db:
        recovery.restore_organisation(db, actor, settings, artifact, target_organisation_id=target)
        assert resolve(db, target, "default_timezone").value == "Etc/GMT-2"
        recorded = dict(db.execute(audit).all())
        assert set(recorded) == {"department.create", "department.settings", "organisation.pause", "organisation.restore"}
        assert recorded["department.create"] is None and recorded["department.settings"] == recorded["organisation.restore"] == target
        db.rollback()
        with Session(engine) as other:
            assert other.get(m.Organisation, target) is other.get(m.Department, actor.department_id) is None
            assert other.scalar(audit) is None


def test_encryption_access_audit_and_expiry(h, settings, monkeypatch):
    engine, actor, instant = h.app.state.engine, _actor(h), now()
    monkeypatch.setattr(recovery, "now", lambda: instant)
    with Session(engine) as db, db.begin():
        artifact = recovery.create_export_artifact(db, actor, settings, expires_in=timedelta(minutes=5))
        content = recovery.open_export_artifact(db, actor, settings, artifact)
        assert content["organisation_id"] == actor.organisation_id
        assert {"identities", "accounts"}.isdisjoint(content["tables"])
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
            recovery.open_export_artifact(db, actor, replace(settings, **{DATA_KEY_ATTR: bytes(32).hex()}), artifact)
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
        for table, field, value, error in (
            ("role_bindings", "department_id", h.seed["department_id"], "parent"),
            ("audit_events", "department_id", h.seed["department_id"], "parent"),
            ("audit_events", "department_id", None, "parent"),
            ("audit_events", "organisation_id", h.seed["organisation_id"], "Foreign organisation"),
        ):
            content = deepcopy(original)
            part = content["tables"][table]
            next(row for row in part["rows"] if row.get("organisation_id") is None)[field] = value
            with pytest.raises(ValueError, match="Checksum"):
                recovery.restore_organisation(db, actor, settings, artifact)
            part["sha256"] = recovery._digest(part["rows"])
            with pytest.raises(ValueError, match=error):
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


def test_retarget_only_organisation_settings_and_reverse_lock_provenance():
    source, target = m.uid(), m.uid()
    rows = [dict(organisation_id=source, scope_type=scope, scope_id=source, locked_by=f"{scope}:{source}")
            for scope in ("organisation", "department", "location", "user")]
    original = deepcopy(rows)
    recovery._retarget("hierarchical_settings", rows, source, target)
    assert rows[0] == dict(organisation_id=target, scope_type="organisation", scope_id=target, locked_by=f"organisation:{target}")
    assert rows[1:] == [dict(row, organisation_id=target) for row in original[1:]]
    recovery._retarget("hierarchical_settings", rows, target, source)
    assert rows == original
    assert "installation_settings" not in recovery._inventory()
    rows[0]["scope_id"] = target
    with pytest.raises(recovery.OrganisationExportError, match="setting scope"):
        recovery._retarget("hierarchical_settings", rows, source, target)


def test_refuse_unsafe_declared_file_paths():
    source = m.uid()
    for path in ("foreign/name", *(source + "/" + suffix for suffix in (
            "../name", "./name", "/name", "", "foo\\bar", "foo\x00bar", "C:/file"))):
        with pytest.raises(ValueError, match="file"):
            recovery._files(source, [(path, b"data")])
    with pytest.raises(ValueError, match="duplicate"):
        recovery._files(source, [(source + "/name", b"one"), (source + "/name", b"two")])


def _template(table):
    defaults = {str: "", int: 0, bool: False, float: 0.0, object: {}, bytes: "",
                date: "2025-01-01", datetime: "2025-01-01T00:00:00+00:00"}
    return {c.name: None if c.nullable else defaults[c.type.python_type] for c in table.c}


def _sealed(settings, source, *, with_file=False, mutate=None, **unsafe):
    """Authenticated synthetic input, independent of the exporter’s filters."""
    parts = {}
    fixtures = {"organisations": {"id": source}, **unsafe}
    for name, table in recovery._inventory().items():
        template = _template(table) if name in fixtures else {}
        if name == "people":
            template.pop("legal_hold", None)
        rows = [{**template, **fixtures[name]}] if name in fixtures else []
        parts[name] = {"rows": rows, "count": len(rows), "sha256": recovery._digest(rows)}
    files = recovery._files(source, [(source + "/report", b"data")]) if with_file else {}
    content = {"organisation_id": source, "tables": parts, "files": files}
    instant = now()
    metadata = {"format": recovery.EXPORT_FORMAT, "organisation_id": source, "artifact_id": m.uid(),
                "created_at": instant.isoformat(), "expires_at": (instant + timedelta(hours=1)).isoformat(),
                "content_sha256": recovery._digest(content)}
    if mutate:
        mutate(content, metadata)
        metadata["content_sha256"] = recovery._digest(content)
    context = "organisation-export:" + recovery._canonical(metadata)
    envelope = recovery.encrypt_secret(recovery._canonical(content), context, settings)
    return {**metadata, "envelope": envelope}


def test_invalid_prefixes_refused_before_database_access(settings):
    source = "c023a2c1-2ad1-4231-b1bc-b8fbb57a6b0d"
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    artifacts = [_sealed(settings, source, with_file=flag) for flag in (True, False)]
    for invalid in ("", " ", ".", "..", "../escape", "/absolute", "a/b", "a\\b", source + "\x00",
                    source.upper(), source.replace("-", ""), 123):
        with pytest.raises(OrganisationContextError):
            recovery.create_export_artifact(None, replace(actor, organisation_id=invalid), settings)
        with pytest.raises(OrganisationContextError):
            recovery.restore_organisation(None, actor, settings, _sealed(settings, invalid), target_organisation_id=m.uid())
        for artifact in artifacts:
            with pytest.raises(OrganisationContextError):
                recovery.restore_organisation(None, actor, settings, artifact, target_organisation_id=invalid)


@pytest.mark.parametrize(("name", "fields"), [
    ("role_bindings", {"role": "operator", "revoked": False}),
    ("role_bindings", {"role": "auditor", "revoked": False}),
    ("support_grants", {}), ("agent_grants", {}), ("command_receipts", {}), ("sessions", {}),
    ("bulk_jobs", {}), ("email_deliveries", {}), ("integration_credentials", {}),
    ("ai_provider_profiles", {"enabled": False, "key_ciphertext": "private"}),
    ("audit_events", {"detail": {"people": [{"legal_hold": True}]}}),
    ("outbox", {"state": "queued"}), ("outbox", {"state": "retry"}),
    ("departments", {"email_settings": {"smtp_enabled": True}}),
    ("score_check_extraction_jobs", {"state": "running"}), ("jobs", {"status": "queued", "input_snapshot": {}}),
])
def test_authenticated_unsafe_rows_refused_before_read_or_restore(settings, name, fields):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    artifact = _sealed(settings, actor.organisation_id, **{name: fields})
    for operation in (recovery.open_export_artifact, recovery.restore_organisation):
        with pytest.raises(recovery.OrganisationExportError, match=f"Non-portable data in {name}"):
            operation(None, actor, settings, artifact)


def test_new_credential_columns_must_be_excluded_or_cleared():
    excluded = recovery._non_portable_tables()
    for name, table in recovery._inventory().items():
        if name in excluded:
            continue
        declared = getattr(tenancy.TABLES[name], "secret_columns", ())
        for column in recovery._archive_columns(table):
            if (column.name in declared or column.name.endswith(("_ciphertext", "_token", "_token_hash", "_secret", "_password"))
                    or column.name.startswith(("encrypted_", "secret_"))
                    or column.name in {"token", "token_hash", "password_hash", "recovery_hashes"}):
                assert recovery._DISCONNECTED.get(name, {}).get(column.name, "unhandled") is None, str(column)


def _extend_people(monkeypatch, *columns):
    metadata = MetaData()
    m.Organisation.__table__.to_metadata(metadata)
    people = m.Person.__table__.to_metadata(metadata)
    for column in columns:
        if column.name not in people.c:
            people.append_column(column)
    if "legal_hold" in people.c:
        item = tenancy.TABLES["people"]
        monkeypatch.setitem(tenancy.TABLES, "people", SimpleNamespace(
            owner=item.owner, stored=item.stored, secret_columns=("legal_hold",)))
    monkeypatch.setattr(m.Base.metadata, "tables", {**m.Base.metadata.tables, "people": people})


@pytest.mark.parametrize("field", [
    "secret_hash", "secret_digest", "secret_encrypted", "recovery_hashes", "secret_ciphertext",
    "encrypted_verifier", "refresh_token", "token_hash", "password_hash",
    "api_key", "private_key", "passphrase", "webhook_url", "credential", "clientSecret", "API-Key",
    "oneTimeLink", "tokenHint", "admin_invite_link", "legalHoldReason", "secretEncrypted",
])
def test_unhandled_credential_fails_before_capture(monkeypatch, field):
    _extend_people(monkeypatch, Column(field, JSON if field == "recovery_hashes" else String))
    with pytest.raises(recovery.OrganisationExportError, match=f"people.{field}"):
        recovery._snapshot(None, m.uid(), ())


def test_omitted_declared_hold_does_not_exempt_other_people_secrets(monkeypatch):
    _extend_people(monkeypatch, Column("legal_hold", Boolean))
    assert "legal_hold" in recovery._inventory()["people"].c
    _extend_people(monkeypatch, Column("legal_hold", Boolean), Column("secret_hash", String))
    with pytest.raises(recovery.OrganisationExportError, match="people.secret_hash"):
        recovery._snapshot(None, m.uid(), ())


def test_declared_secret_blocks_existing_archive_and_capture(monkeypatch, settings):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({INSTALLATION_ADMIN_ROLE}), None, m.uid())
    artifact = _sealed(settings, actor.organisation_id,
                       people={"organisation_id": actor.organisation_id, "work_extension": "private"})
    declaration = tenancy.TABLES["people"]
    monkeypatch.setitem(tenancy.TABLES, "people", SimpleNamespace(
        owner=declaration.owner, stored=declaration.stored, secret_columns=("work_extension",)))
    with pytest.raises(recovery.OrganisationExportError, match="people.work_extension"):
        recovery._snapshot(None, actor.organisation_id, ())
    for operation in (recovery.open_export_artifact, recovery.restore_organisation):
        with pytest.raises(recovery.OrganisationExportError, match="people.work_extension"):
            operation(None, actor, settings, artifact)


def test_declared_secrets_accept_only_excluded_or_null_projected_columns(monkeypatch):
    for name, key in (("agent_tokens", "challenge"), ("ai_provider_profiles", "key_ciphertext")):
        item = tenancy.TABLES[name]
        monkeypatch.setitem(tenancy.TABLES, name, SimpleNamespace(
            owner=item.owner, stored=item.stored, secret_columns=(key,)))
    assert {"agent_tokens", "ai_provider_profiles"} <= recovery._inventory().keys()
    monkeypatch.setitem(recovery._DISCONNECTED["ai_provider_profiles"], "key_ciphertext", False)
    with pytest.raises(recovery.OrganisationExportError, match="ai_provider_profiles.key_ciphertext"):
        recovery._inventory()


@pytest.fixture
def recovery_contracts(monkeypatch):
    # Only the columns exercised at the recovery boundary, from #5832 and #5781.
    metadata = MetaData()
    for name, stored, fields in (
        ("organisation_closures", "export_artifact", {"state": String, "export_artifact": LargeBinary}),
        ("organisation_closure_events", "detail", {"action": String, "detail": JSON}),
        ("subscription_dunning_schedules", "", {"enabled": Boolean, "target_state": String}),
        ("subscription_dunning_outbox", "payload", {
            "schedule_id": String, "dedupe_key": String, "attempts": Integer, "state": String,
            "payload": JSON, "last_error": String}),
    ):
        Table(name, metadata, Column("id", String, primary_key=True), Column("organisation_id", String),
              *(Column(field, kind) for field, kind in fields.items()), prefixes=["TEMPORARY"])
        monkeypatch.setitem(tenancy.TABLES, name, tenancy.Table(tenancy.DIRECT, stored))
    monkeypatch.setattr(m.Base.metadata, "tables", {**m.Base.metadata.tables, **metadata.tables})
    return metadata


@pytest.mark.parametrize(("name", "fields"), [
    ("organisation_closures", {"state": "pending"}),
    ("organisation_closures", {"state": "cancelled", "export_artifact": recovery._encode(b"nested")}),
    ("subscription_dunning_schedules", {"enabled": True, "target_state": "suspended"}),
    ("subscription_dunning_schedules", {"enabled": 0, "target_state": "suspended"}),
    ("subscription_dunning_outbox", {"state": "queued", "payload": {"audience_cursor": [m.uid(), m.uid(), True]}}),
    ("outbox", {"kind": "subscription_dunning", "state": "queued", "payload": {"recipient_ids": [m.uid()]}}),
    ("outbox", {"kind": "email", "state": "retry", "payload": {"event_id": "subscription_dunning"}}),
    ("email_deliveries", {"state": "queued", "source_outbox_id": m.uid(), "outbox_id": m.uid()}),
    *(("subscription_dunning_outbox", {"state": state, "payload": {"channel": "email"}})
      for state in ("queued", "failed", "processing")),
])
def test_signed_replay_refused_before_access_or_insert(recovery_contracts, settings, name, fields):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    scope = ({"department_id": actor.department_id} if tenancy.TABLES[name].owner == tenancy.DEPARTMENT
             else {"organisation_id": actor.organisation_id})
    artifact = _sealed(settings, actor.organisation_id, **{name: {**scope, **fields}})
    with pytest.raises(recovery.OrganisationExportError, match=f"Non-portable data in {name}"):
        recovery.open_export_artifact(None, actor, settings, artifact)
    for target in (actor.organisation_id, m.uid()):
        with pytest.raises(recovery.OrganisationExportError, match=f"Non-portable data in {name}"):
            recovery.restore_organisation(None, actor, settings, artifact, target_organisation_id=target)


@pytest.mark.parametrize("state", ["queued", "failed", "processing", "sent", "superseded"])
def test_dunning_capture_preserves_occurrence_and_terminal_history(state):
    item = {"id": m.uid(), "dedupe_key": m.uid(), "attempts": 3, "state": state,
            "payload": {"target_state": "restricted"}, "last_error": "delivery failure"}
    original = deepcopy(item)
    captured = recovery._disconnect("subscription_dunning_outbox", item)
    assert item == original
    if state in {"sent", "superseded"}:
        assert captured == original
    else:
        assert captured == {**original, "state": "superseded", "payload": {}, "last_error": None}


def test_capture_projection_omits_holds_and_closures_and_disables_schedules(monkeypatch, recovery_contracts):
    _extend_people(monkeypatch, Column("legal_hold", Boolean))
    source = m.uid()
    statements = {}

    def collect(statement):
        table, = statement.get_final_froms()
        statements[table.name] = statement
        if table.name == "organisations":
            return [[source if c.name == "id" else None for c in table.c]]
        return []

    snapshot = recovery._snapshot(SimpleNamespace(execute=collect), source, ())
    assert snapshot["tables"]["organisation_closures"]["rows"] == []
    assert "organisation_closures" not in statements
    assert "organisation_closure_events" in statements
    assert "legal_hold" not in str(statements["people"])
    for name, key, expected in (("subscription_dunning_schedules", "enabled", False),
                                ("ai_provider_profiles", "key_ciphertext", None)):
        projected = statements[name].selected_columns[key]
        assert projected.element.value is expected


@pytest.mark.parametrize("hold", [True, False, None])
def test_authenticated_hold_is_never_read_or_used(monkeypatch, settings, hold):
    _extend_people(monkeypatch, Column("legal_hold", Boolean))
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({INSTALLATION_ADMIN_ROLE}), None, m.uid())
    artifact = _sealed(settings, actor.organisation_id, people={"organisation_id": actor.organisation_id, "legal_hold": hold})
    for operation in (recovery.open_export_artifact, recovery.restore_organisation):
        with pytest.raises(recovery.OrganisationExportError, match="Column inventory mismatch for table people"):
            operation(None, actor, settings, artifact)


def test_pre_hold_people_cannot_restore_into_hold_schema(monkeypatch, settings):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    artifact = _sealed(settings, actor.organisation_id, people={"id": m.uid(), "organisation_id": actor.organisation_id})
    _extend_people(monkeypatch, Column("legal_hold", Boolean))
    for target in (actor.organisation_id, m.uid()):
        with pytest.raises(recovery.OrganisationExportError, match="independent legal hold"):
            recovery.restore_organisation(None, actor, settings, artifact, target_organisation_id=target)


def _legacy_connection():
    driver = SimpleNamespace(in_transaction=False)

    def begin(statement):
        assert statement == "BEGIN" and not driver.in_transaction
        driver.in_transaction = True

    return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"),
                           connection=SimpleNamespace(driver_connection=driver), exec_driver_sql=begin)


@pytest.mark.parametrize("mutate", [
    lambda c, m: c.update(legal_hold=False),
    lambda c, m: c["tables"]["people"].update(legal_hold=True),
    lambda c, m: c["tables"]["audit_events"].update(token_hash="private"),
    lambda c, m: c["tables"]["people"].update(count=False),
    lambda c, m: c["tables"]["people"].update(rows={}, sha256=recovery._digest({})),
    lambda c, m: next(iter(c["files"].values())).update(token_hash="private"),
    lambda c, m: m.update(artifact_id={"token_hash": "private"}),
    lambda c, m: m.update(created_at={"legal_hold": True}),
])
def test_signed_extra_metadata_or_wrong_shape_refused(settings, mutate):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    artifact = _sealed(settings, actor.organisation_id, with_file=True, mutate=mutate)
    for operation in (recovery.open_export_artifact, recovery.restore_organisation):
        with pytest.raises(recovery.OrganisationExportError):
            operation(None, actor, settings, artifact)


@pytest.mark.parametrize("operation", [
    recovery.create_export_artifact, recovery.open_export_artifact, recovery.restore_organisation,
])
@pytest.mark.parametrize(("table", "fields"), [
    ("people", {"work_extension": {"legal_hold": False}}), ("people", {"work_extension": ["text"]}),
    ("people", {"work_extension": 123}), ("people", {"directory_order": True}), ("people", {"active": 1}),
    ("people", {"work_extension": None}), ("people", {"inactive_from": {"access_token": "private"}}),
    ("audit_events", {"detail": {"changes": [{"field": "legalHoldReason", "before": "private", "after": None}]}}),
    ("audit_events", {"before_summary": {"changes": [{"field": "api_key", "after": "private"}]}}),
    ("audit_events", {"after_summary": {"provenance": {"input_manifest_tokens": ["private"]}}}),
    ("audit_events", {"detail": {"input_manifest": {"format": 3, "components": {}, "token": "0" * 64}}}),
    *(("audit_events", {"detail": {"previous": [{"child": {key: "private"}}]}})
      for key in ("access_token", "clientSecret", "one_time_link", "oneTimeLink", "legalHoldReason",
                  "recovery_hashes", "admin_invite_link", "token_hint", "secretEncrypted", "secret_encrypted", "webhook-url",
                  "privateKey", "token_hash", "input_tokens", "token", "csrfHash", "secret_ciphertext",
                  "client_secret_changed", "APIKey", "adminInviteLink", "recoveryHashes", "tokenHint")),
])
def test_sensitive_or_mistyped_values_refused_at_both_boundaries(monkeypatch, settings, table, fields, operation):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    scope = {"organisation_id": actor.organisation_id}
    record = {"id": m.uid(), **scope, **fields}
    if table == "audit_events":
        record["department_id"] = actor.department_id
    artifact = _sealed(settings, actor.organisation_id, departments={"id": actor.department_id, **scope},
                       **{table: record})
    db, args = None, (artifact,)
    if operation is recovery.create_export_artifact:
        content = recovery._open(actor, settings, artifact)
        monkeypatch.setattr(recovery, "_snapshot", lambda *_: content)
        connection = _legacy_connection()
        db = SimpleNamespace(connection=lambda: connection, info={}, in_nested_transaction=lambda: False)
        args = ()
    with pytest.raises(recovery.OrganisationExportError, match=f"^Non-portable data in {table}$"):
        operation(db, actor, settings, *args)


def test_recovery_preserves_typed_audit_flags_counts_and_scheduling_evidence(settings):
    from packages.domain.input_manifest import FORMAT, digest

    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    scope = {"organisation_id": actor.organisation_id}
    components = {"content": digest("synthetic")}
    detail = {"client_secret_changed": True, "input_tokens": 5, "output_tokens": None,
              "credential_id": m.uid(), "pass_mark": 1,
              "changes": [{"field": "client_secret_changed", "before": False, "after": True}],
              "provenance": {"input_manifest_tokens": [digest("a"), digest("b")]},
              "previous": {"client_secret_changed": False}, "overlap_conflicts": [],
              "overlap_conflict_token": digest("overlap"),
              "operand": {"kind": "relative", "token": "today"},
              "input_manifest": {"components": components, "format": FORMAT,
                                 "token": digest({"format": FORMAT, **components}), "review_token": digest("review")}}
    artifact = _sealed(settings, actor.organisation_id, departments={"id": actor.department_id, **scope},
                       audit_events={**scope, "department_id": actor.department_id, "detail": detail})
    _, _, rows, _ = recovery._verified_artifact(actor, settings, artifact)
    assert rows["audit_events"][0]["detail"] == detail


def test_export_entry_distinguishes_secret_values_from_audit_evidence():
    detail = {"oneTimeLink": "private", "secret_encrypted": "private", "recovery_hashes": ["private"],
              "admin_invite_link": "private", "client_secret_changed": False, "input_tokens": 0}
    assert {k: v for k, v in detail.items() if not recovery.sensitive_export_entry(None, detail, k)} == {
        "client_secret_changed": False, "input_tokens": 0}


def test_authenticated_redaction_cannot_downgrade_to_legacy_people(monkeypatch, settings):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    source = actor.organisation_id
    admin = replace(actor, roles=frozenset({INSTALLATION_ADMIN_ROLE}))
    records = {"organisations": {"id": source}, "people": {"id": m.uid(), "organisation_id": source}}

    def execute(statement):
        assert connection.connection.driver_connection.in_transaction
        table, = statement.get_final_froms()
        if table.name in records:
            values = {**_template(table), **records[table.name]}
            return [[values[c.name] for c in statement.selected_columns]]
        return []

    def get_columns(name):
        assert connection.connection.driver_connection.in_transaction
        return [{"name": c.name} for c in m.Base.metadata.tables[name].c]

    connection = _legacy_connection()
    events = []
    db = SimpleNamespace(connection=lambda: connection, info={}, in_nested_transaction=lambda: False,
                         execute=execute, add=events.append, flush=lambda: None)
    monkeypatch.setattr(recovery, "inspect", lambda _: SimpleNamespace(get_columns=get_columns))
    legacy = recovery.create_export_artifact(db, admin, settings)
    assert legacy["format"] == 1
    with monkeypatch.context() as expanded:
        _extend_people(expanded, Column("legal_hold", Boolean))
        records["people"]["legal_hold"] = True
        artifact = recovery.create_export_artifact(db, admin, settings)
        assert artifact["format"] == 2
        assert artifact["content_sha256"] == legacy["content_sha256"]
        assert "legal_hold" not in repr(recovery.open_export_artifact(db, admin, settings, artifact))
    assert [event.action for event in events] == ["organisation.export", "organisation.export", "organisation.export.read"]
    content, _, rows, _ = recovery._verified_artifact(actor, settings, artifact)
    assert "legal_hold" not in rows["people"][0]
    assert recovery._digest(content) == artifact["content_sha256"]
    for target in (source, m.uid()):
        with pytest.raises(recovery.OrganisationExportError, match="independent legal hold"):
            recovery.restore_organisation(None, actor, settings, artifact, target_organisation_id=target)
        with pytest.raises(recovery.OrganisationExportError, match="authenticate"):
            recovery.restore_organisation(None, actor, settings, {**artifact, "format": 1}, target_organisation_id=target)


@pytest.mark.parametrize("failure", ["unavailable", "empty", "partial", "duplicate", "expanded"])
def test_ambiguous_people_schema_cannot_establish_legacy_restore(monkeypatch, settings, failure):
    actor = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"operator"}), None, m.uid())
    artifact = _sealed(settings, actor.organisation_id, people={"id": m.uid(), "organisation_id": actor.organisation_id})
    columns = [{"name": col.name} for col in m.Person.__table__.c]

    def get_columns(name):
        assert name == "people" and connection.read_people and connection.connection.driver_connection.in_transaction
        if failure == "unavailable":
            raise SQLAlchemyError("unavailable")
        return {"empty": [], "partial": columns[:-1], "duplicate": columns + columns[:1],
                "expanded": [*columns, {"name": "legal_hold"}]}[failure]

    def read(statement):
        assert connection.connection.driver_connection.in_transaction
        assert "people" in str(statement)
        connection.read_people = True

    monkeypatch.setattr(recovery, "inspect", lambda _: SimpleNamespace(get_columns=get_columns))
    db = SimpleNamespace(connection=lambda: connection, info={}, in_nested_transaction=lambda: False, execute=read)
    for target in (actor.organisation_id, m.uid()):
        connection = _legacy_connection()
        db.info.clear()
        with pytest.raises(recovery.OrganisationExportError, match="people schema"):
            recovery.restore_organisation(db, actor, settings, artifact, target_organisation_id=target)


@pytest.fixture
def recovery_connection(h, recovery_contracts):
    # Keep the contract projections local to this connection, even after the real tables land.
    with h.app.state.engine.connect() as connection:
        recovery_contracts.create_all(connection, checkfirst=False)
        connection.commit()
        yield connection


@pytest.mark.parametrize("remap", [False, True])
def test_recovery_keeps_evidence_without_purge_or_dunning_work(h, settings, recovery_contracts, recovery_connection, remap):
    engine, neighbour = recovery_connection, _actor(h)
    actor = _actor(h, organisation=m.uid(), department=m.uid())
    source = actor.organisation_id
    target = m.uid() if remap else source
    tables = recovery_contracts.tables
    schedules = tables["subscription_dunning_schedules"]
    outbox = tables["subscription_dunning_outbox"]
    closures = tables["organisation_closures"]
    events = tables["organisation_closure_events"]
    with Session(engine) as db, db.begin():
        bind_organisation(db, neighbour.organisation_id)
        db.execute(schedules.insert().values(id=m.uid(), organisation_id=neighbour.organisation_id,
                                             enabled=True, target_state="restricted"))
    before = _neighbour(engine, neighbour)
    with Session(engine) as db:
        bind_organisation(db, source)
        db.add(m.Organisation(id=source, name="Synthetic"))
        db.flush()
        db.add(m.Department(id=actor.department_id, organisation_id=source, name="Synthetic"))
        db.flush()
        recovery.record_event(db, actor, "department.settings", reason="Current")
        db.flush()
        db.execute(closures.insert().values(id=m.uid(), organisation_id=source,
                                            state="pending", export_artifact=b"nested"))
        event = dict(id=m.uid(), organisation_id=source, action="exported", detail={"bytes": 6})
        db.execute(events.insert().values(**event))
        schedule = dict(id=m.uid(), organisation_id=source, enabled=True, target_state="suspended")
        db.execute(schedules.insert().values(**schedule))
        item = dict(id=m.uid(), organisation_id=source, schedule_id=schedule["id"], dedupe_key=m.uid(),
                    attempts=2, state="queued", last_error=None,
                    payload={"channel": "email", "audience_cursor": [actor.department_id, actor.identity_id, True]})
        db.execute(outbox.insert().values(**item))
        sent = {**item, "id": m.uid(), "dedupe_key": m.uid(), "state": "sent",
                "payload": {"channel": "email", "handoff": "notification_outbox"}}
        db.execute(outbox.insert().values(**sent))
        # The subscription item has handed off to a department. Its email child
        # has a separate retry lifecycle and a durable delivery address.
        parent, child, note = m.uid(), m.uid(), m.uid()
        parent_key = f"subscription-dunning:{sent['id']}:{actor.department_id}:{actor.identity_id}"
        child_key = f"notification-email:{note}"
        db.add(m.Outbox(id=parent, department_id=actor.department_id, event_key=parent_key,
                        kind="subscription_dunning", state="queued",
                        payload={"recipient_ids": [actor.identity_id], "dedupe_key": sent["dedupe_key"], "channel": "email"}))
        db.add(m.Outbox(id=child, department_id=actor.department_id, event_key=child_key,
                        kind="email", state="retry", last_error="delivery failure",
                        payload={"notification_id": note, "event_id": "subscription_dunning"}))
        db.flush()
        db.add(m.EmailDelivery(department_id=actor.department_id, identity_id=actor.identity_id,
                               outbox_id=child, source_outbox_id=parent, sender_mode="smtp",
                               address="synthetic@example.invalid", state="queued"))
        db.flush()
        artifact = recovery.create_export_artifact(db, actor, settings)
        content = recovery.open_export_artifact(db, actor, settings, artifact)
        assert recovery._digest(content) == artifact["content_sha256"]
        assert content["tables"][closures.name]["rows"] == []
        assert content["tables"][events.name]["rows"] == [event]
        assert content["tables"][schedules.name]["rows"] == [{**schedule, "enabled": False}]
        inert = {**item, "state": "superseded", "payload": {}, "last_error": None}
        assert {r["id"]: r for r in content["tables"][outbox.name]["rows"]} == {item["id"]: inert, sent["id"]: sent}
        assert {r["id"]: (r["event_key"], r["state"], r["payload"], r["last_error"])
                for r in content["tables"]["outbox"]["rows"]} == {
            parent: (parent_key, "superseded", {}, None), child: (child_key, "superseded", {}, None)}
        assert content["tables"]["email_deliveries"]["rows"] == []
        assert "synthetic@example.invalid" not in repr(content)
        assert db.scalar(select(schedules.c.enabled).where(schedules.c.id == schedule["id"])) is True
        assert db.scalar(select(outbox.c.state).where(outbox.c.id == item["id"])) == "queued"
    with Session(engine) as db, db.begin():
        result = recovery.restore_organisation(db, actor, settings, artifact, target_organisation_id=target)
        assert result["readback_content_sha256"] == artifact["content_sha256"]
        assert db.scalar(select(closures.c.id).where(closures.c.organisation_id == target)) is None
        for table, expected in ((schedules, {**schedule, "enabled": False}), (outbox, inert), (outbox, sent), (events, event)):
            restored = db.execute(select(table).where(table.c.id == expected["id"])).mappings().one()
            assert restored == {**expected, "organisation_id": target}
        assert db.scalar(select(m.EmailDelivery.id).where(m.EmailDelivery.source_outbox_id == parent)) is None
        for key, event_key in ((parent, parent_key), (child, child_key)):
            row = db.get(m.Outbox, key)
            assert (row.event_key, row.state, row.payload, row.last_error) == (event_key, "superseded", {}, None)
        assert set(db.scalars(select(m.AuditEvent.action).filter_by(department_id=actor.department_id))) == {
            "department.settings", "organisation.pause", "organisation.restore"}
    assert _neighbour(engine, neighbour) == before


@pytest.mark.parametrize("capture", [False, True])
def test_sqlite_hold_migration_after_reflection_cannot_commit_stale_recovery(h, settings, monkeypatch, capture):
    engine, actor = h.app.state.engine, _actor(h, organisation=m.uid(), department=m.uid())
    artifact, _ = _source(engine, actor, settings)
    with Session(engine) as db:
        result = recovery.restore_organisation(db, actor, settings, artifact)
        assert result["readback_content_sha256"] == artifact["content_sha256"]
        db.rollback()
    verify = recovery._verify_people_schema

    def migrate_after_read(db, table):
        verify(db, table)
        # A second WAL connection can commit DDL while the reader retains its old snapshot.
        with engine.begin() as writer:
            writer.execute(text("ALTER TABLE people ADD COLUMN legal_hold BOOLEAN NOT NULL DEFAULT FALSE"))

    monkeypatch.setattr(recovery, "_verify_people_schema", migrate_after_read)
    with Session(engine) as db:
        with pytest.raises(OperationalError, match="database is locked") as stale:
            if capture:
                recovery.create_export_artifact(db, _actor(h), settings)
            else:
                recovery.restore_organisation(db, actor, settings, artifact)
        assert stale.value.orig.sqlite_errorname == "SQLITE_BUSY_SNAPSHOT"
        db.rollback()
    with Session(engine) as db:
        assert db.scalar(text("SELECT legal_hold FROM people LIMIT 1")) == 0
        assert db.get(m.Organisation, actor.organisation_id) is None
        assert db.scalar(select(m.Person.id).where(m.Person.organisation_id == actor.organisation_id)) is None
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action.in_(
            ["organisation.export", "organisation.restore"]))) is None


def test_hold_added_after_authentic_export_blocks_both_destinations(h, settings, monkeypatch):
    engine, actor = h.app.state.engine, _actor(h, role=INSTALLATION_ADMIN_ROLE)
    operator = _actor(h)
    with Session(engine) as db, db.begin():
        artifact = recovery.create_export_artifact(db, actor, settings)
        content = recovery.open_export_artifact(db, actor, settings, artifact)
        assert artifact["format"] == 1
        person = content["tables"]["people"]["rows"][0]["id"]
    with engine.begin() as connection:
        # Simulate an expanded database before every running process has the new model.
        connection.execute(text("ALTER TABLE people ADD COLUMN legal_hold BOOLEAN DEFAULT FALSE"))
        connection.execute(text("UPDATE people SET legal_hold = TRUE WHERE id = :id"), {"id": person})
    target = m.uid()
    with Session(engine) as db, pytest.raises(recovery.OrganisationExportError, match="people schema"):
        recovery.create_export_artifact(db, actor, settings)
    for principal, destination in ((actor, actor.organisation_id), (operator, target)):
        with Session(engine) as db, pytest.raises(recovery.OrganisationExportError, match="independent legal hold"):
            recovery.restore_organisation(db, principal, settings, artifact, target_organisation_id=destination)
    _extend_people(monkeypatch, Column("legal_hold", Boolean))
    with Session(engine) as db:
        fresh = recovery.create_export_artifact(db, actor, settings)
        assert fresh["format"] == 2
        plaintext = recovery.open_export_artifact(db, actor, settings, fresh)
        assert recovery._digest(plaintext) == fresh["content_sha256"]
        assert plaintext["tables"]["people"] == content["tables"]["people"]
        assert "legal_hold" not in repr(plaintext)
        with pytest.raises(recovery.OrganisationExportError, match="independent legal hold"):
            recovery.restore_organisation(db, actor, settings, fresh)
        assert db.scalar(text("SELECT legal_hold FROM people WHERE id = :id"), {"id": person}) == 1
        assert db.get(m.Organisation, target) is None


def test_delivery_history_survives_but_queued_payloads_and_consumer_tokens_do_not():
    from apps.api.services.jobs import _FILL_OPTIONS_CONSUMERS

    for state in ("sent", "available_in_app", "superseded"):
        event = {"state": state, "payload": {"event": "retained"}}
        assert recovery._disconnect("outbox", event) == event
    queued = {"state": "retry", "payload": {"event": "private"}, "last_error": "private"}
    assert recovery._disconnect("outbox", queued) == {"state": "superseded", "payload": {}, "last_error": None}
    job = {"status": "succeeded", "input_snapshot": {_FILL_OPTIONS_CONSUMERS: [{"token_hash": "private"}], "inputs": []}}
    assert recovery._disconnect("jobs", job) == {"status": "succeeded", "input_snapshot": {"inputs": []}}
    assert _FILL_OPTIONS_CONSUMERS in job["input_snapshot"]
