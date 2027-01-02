"""Organisation recovery using the real schema, envelope and audit writer."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import select, text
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


def _sealed(settings, source, *, with_file=False, **unsafe):
    """Authenticated synthetic input, independent of the exporter’s filters."""
    parts = {}
    fixtures = {"organisations": {"id": source}, **unsafe}
    for name, table in recovery._inventory().items():
        rows = [{**dict.fromkeys(table.c.keys()), **fixtures[name]}] if name in fixtures else []
        parts[name] = {"rows": rows, "count": len(rows), "sha256": recovery._digest(rows)}
    files = recovery._files(source, [(source + "/report", b"data")]) if with_file else {}
    content = {"organisation_id": source, "tables": parts, "files": files}
    instant = now()
    metadata = {"format": recovery.EXPORT_FORMAT, "organisation_id": source, "artifact_id": m.uid(),
                "created_at": instant.isoformat(), "expires_at": (instant + timedelta(hours=1)).isoformat(),
                "content_sha256": recovery._digest(content)}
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
    for name, table in recovery._inventory().items():
        if name in recovery._NON_PORTABLE:
            continue
        for column in table.c:
            if (column.name.endswith(("_ciphertext", "_token", "_token_hash", "_secret", "_password"))
                    or column.name.startswith("encrypted_") or column.name in {"token", "token_hash", "password_hash"}):
                assert recovery._DISCONNECTED.get(name, {}).get(column.name, "unhandled") is None, str(column)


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
