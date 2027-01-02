"""Synthetic evidence at the recovery boundary, independent of live session retention."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import Column, MetaData, String, Table, select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor, session_actor
from apps.api.db import bind_organisation
from apps.api.errors import Problem
from apps.api.services import organisation_export as recovery
from packages.contracts import tenancy
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE, SYSTEM_ROLES

from .test_organisation_export import _actor, _sealed, _source, _template, settings  # noqa: F401
from .test_person_accounts import linked  # noqa: F401
from .test_support_access import OURS, adopt, decide, enter, harbour, inside, platform, runtime  # noqa: F401


@pytest.fixture
def admin():
    return Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({INSTALLATION_ADMIN_ROLE}), None, m.uid())


def _archive(config, admin, name, fields):
    return _sealed(config, admin.organisation_id,
                   departments={"id": admin.department_id, "organisation_id": admin.organisation_id},
                   **{name: {"department_id": admin.department_id, "actor_id": admin.identity_id,
                             "id": m.uid(), "reason": "Synthetic private reason", **fields}})


def _refused_before_access(config, admin, artifact, message):
    operator = replace(admin, roles=frozenset(SYSTEM_ROLES), organisation_id=m.uid())
    for actor in (admin, operator):
        with pytest.raises(recovery.OrganisationExportError, match=message):
            recovery._verified_artifact(actor, config, artifact)
        with pytest.raises(recovery.OrganisationExportError, match=message):
            recovery.open_export_artifact(None, actor, config, artifact)
        for target in (admin.organisation_id, m.uid()):
            if actor is admin and target != admin.organisation_id:
                with pytest.raises(Problem, match="role"):
                    recovery.restore_organisation(None, actor, config, artifact, target_organisation_id=target)
            else:
                with pytest.raises(recovery.OrganisationExportError, match=message):
                    recovery.restore_organisation(None, actor, config, artifact, target_organisation_id=target)


@pytest.mark.parametrize(("name", "fields"), [
    ("audit_events", {"action": "support.request", "detail": {"requested_by": "operator"}}),
    ("audit_events", {"action": "support.legacy"}),
    ("audit_events", {"action": "command.refused", "support_grant_id": "", "outcome": "denied"}),
    ("audit_events", {"action": "department.settings", "impersonator_id": "operator", "user_agent": "private"}),
    ("audit_events", {"action": "command.refused", "detail": {"error_code": "SUPPORT_READ_ONLY"}}),
    ("audit_events", {"action": "command.refused", "detail": {"command_kind": "session.revoke"}}),
    ("audit_events", {"action": "department.settings", "detail": {"previous": {"support_grant_id": "private"}}}),
    ("audit_events", {"action": "department.settings", "detail": {
        "changes": [{"field": "impersonator_id", "before": "private", "after": None}]}}),
    ("audit_events", {"action": "auth.sign_out", "detail": {"identity_id": "operator", "device_label": "private"}}),
    ("audit_events", {"action": "auth.session_revoke", "target_id": "pruned",
                      "detail": {"identity_id": "operator", "session_id": "different", "network_label": "private"}}),
    ("audit_events", {"action": "session.revoke", "target_id": "pruned", "detail": {}}),
    ("definition_history", {"kind": "session", "object_id": "pruned", "snapshot": {"revoked": True}}),
])
def test_authenticated_restricted_history(settings, admin, name, fields):  # noqa: F811
    artifact = _archive(settings, admin, name, fields)
    original = artifact.copy()
    _refused_before_access(settings, admin, artifact, f"^Non-portable data in {name}$")
    assert artifact == original


def test_conflicting_paired_revocations_cannot_clear_each_other(settings, admin):  # noqa: F811
    def pair(content, _):
        part = content["tables"]["audit_events"]
        command, = part["rows"]
        part["rows"].append({**command, "action": "auth.session_revoke", "id": m.uid(),
                             "detail": {"identity_id": m.uid()}})
        part.update(count=2, sha256=recovery._digest(part["rows"]))

    artifact = _sealed(settings, admin.organisation_id, mutate=pair,
                       departments={"id": admin.department_id, "organisation_id": admin.organisation_id},
                       audit_events={"department_id": admin.department_id, "actor_id": admin.identity_id,
                                     "action": "session.revoke", "id": m.uid(), "target_id": m.uid(),
                                     "correlation_id": m.uid(), "detail": {"identity_id": m.uid()}})
    _refused_before_access(settings, admin, artifact, "^Non-portable data in audit_events$")


@pytest.mark.parametrize(("name", "fields"), [
    ("audit_events", {"action": "auth.sign_in", "detail": {"method": "password"}}),
    ("audit_events", {"action": "department.settings", "organisation_id": None}),
    ("audit_events", {"action": "command.refused", "detail": {"command_kind": "catalogue.create"}}),
    ("definition_history", {"kind": "policy", "snapshot": {"name": "Synthetic policy"}}),
])
def test_healthy_legacy_history_round_trips(settings, admin, name, fields):  # noqa: F811
    artifact = _archive(settings, admin, name, fields)
    content, tables, rows, _ = recovery._verified_artifact(admin, settings, artifact)
    recovery._dependencies(tables, rows)
    assert recovery._digest(content) == artifact["content_sha256"]
    row, = rows[name]
    assert {key: row[key] for key in fields} == fields


@pytest.mark.parametrize("attribution", ["agent_grant_id", "support_grant_id"])
def test_delegation_denied_before_processing(admin, attribution):
    for value in ("", m.uid()):
        actor = replace(admin, **{attribution: value})
        for operation in (recovery.create_export_artifact, recovery.open_export_artifact, recovery.restore_organisation):
            args = () if operation is recovery.create_export_artifact else ({},)
            with pytest.raises(Problem) as denied:
                operation(None, actor, None, *args)
            assert denied.value.code == "FORBIDDEN"


def _capture(admin, records, queries):
    def collect(statement):
        table, = statement.get_final_froms()
        queries.add(table.name)
        if table.name == "organisations":
            return [[admin.organisation_id if c.name == "id" else None for c in table.c]]
        if table.name in records:
            row = {**_template(table), **records[table.name]}
            return [[row[col.name] for col in statement.selected_columns]]
        return []

    return recovery._snapshot(SimpleNamespace(execute=collect), admin.organisation_id, ())


@pytest.mark.parametrize(("name", "fields"), [
    ("audit_events", {"action": "support.approve"}),
    ("audit_events", {"action": "command.refused", "impersonator_id": "operator"}),
    ("audit_events", {"action": "auth.sign_out"}),
    ("definition_history", {"kind": "session"}),
])
def test_refuse_capture_before_projection(admin, name, fields, monkeypatch):
    original = recovery._disconnect

    def project(table, row):
        assert table != name
        return original(table, row)

    monkeypatch.setattr(recovery, "_disconnect", project)
    with pytest.raises(recovery.OrganisationExportError, match=f"^Non-portable data in {name}$"):
        _capture(admin, {name: fields}, set())


def test_session_only_descendants_cannot_be_captured_or_injected(monkeypatch, admin, settings):  # noqa: F811
    metadata = MetaData()
    # Child declared first so the result cannot depend on inventory order.
    for name, parent in (("synthetic_child", "synthetic_parent"), ("synthetic_parent", "sessions")):
        Table(name, metadata, Column("id", String, primary_key=True), Column("parent_id", String),
              Column("secret_hash" if name == "synthetic_child" else "label", String))
        monkeypatch.setitem(tenancy.TABLES, name, tenancy.Table(tenancy.via("parent_id", parent)))
    Table("synthetic_mixed", metadata, Column("id", String, primary_key=True),
          Column("session_id", String), Column("department_id", String))
    mixed = tenancy.Owner("organisation", parents=(("session_id", "sessions"), ("department_id", "departments")))
    monkeypatch.setitem(tenancy.TABLES, "synthetic_mixed", tenancy.Table(mixed))
    monkeypatch.setattr(m.Base.metadata, "tables", {**m.Base.metadata.tables, **metadata.tables})
    queries = set()
    snapshot = _capture(admin, {}, queries)
    assert {"synthetic_mixed", "audit_events", "definition_history"} <= queries
    for name in ("sessions", "session_activity", "synthetic_parent", "synthetic_child"):
        assert name not in queries
        assert snapshot["tables"][name]["rows"] == []
        artifact = _sealed(settings, admin.organisation_id, **{name: {}})
        _refused_before_access(settings, admin, artifact, f"^Non-portable data in {name}$")


@pytest.mark.parametrize(("name", "row"), [
    ("support_grants", {}),
    ("support_audit_events", {}),
    ("sessions", {"support_grant_id": "grant", "revoked": True}),
    ("command_receipts", {"command_kind": "session.revoke", "result": {"session": {"id": "pruned"}}}),
    ("audit_events", {"action": "command.refused", "target_type": "support",
                      "impersonator_id": None, "support_grant_id": None}),
    ("audit_events", {"action": "command.refused", "outcome": "denied"}),
])
def test_restricted_evidence_in_related_rows(name, row):
    assert recovery.restricted_export_evidence(name, row)


def test_real_support_history_blocks_capture_only_in_its_organisation(inside, settings, caplog):  # noqa: F811
    h, organisation, administrator, grant, client = inside
    engine = h.app.state.engine
    refusal = client.post("/api/commands", json={"kind": "catalogue.create", "payload": {
        "catalogue": "people", "value": {"display_name": "Synthetic person"}, "reason": "Synthetic request"}},
        headers={"idempotency-key": "synthetic-refusal", "user-agent": "SyntheticPrivateAgent"})
    assert refusal.status_code == 403 and refusal.json()["error"]["code"] == "SUPPORT_READ_ONLY"
    left = client.post(OURS + "/leave")
    assert left.status_code == 200
    adopt(client, left)
    assert enter(h, organisation, grant).post("/auth/logout").status_code == 200
    assert decide(administrator, grant, "end")["state"] == "ended"

    with Session(engine) as db:
        actor = session_actor(db, administrator.cookies["rota_session"], administrator.cookies["rota_csrf"], h.settings)
        assert actor.organisation_id == organisation and actor.permits(INSTALLATION_ADMIN_ROLE)
        assert not actor.permits(*SYSTEM_ROLES)
        bind_organisation(db, organisation)
        events = select(m.AuditEvent.__table__).where(m.AuditEvent.department_id == actor.department_id)
        stored = db.execute(events.order_by(m.AuditEvent.seq)).mappings().all()
        restricted = [row for row in stored if recovery.restricted_export_evidence("audit_events", row)]
        assert {row["action"] for row in restricted} == {
            "support.request", "support.approve", "support.open", "support.leave", "support.end",
            "command.refused", "auth.sign_out"}
        denied, = [row for row in restricted if row["action"] == "command.refused"]
        assert denied["support_grant_id"] == grant["id"] and denied["outcome"] == "denied"
        assert denied["impersonator_id"] == h.seed["identities"]["operator"]
        logout, = [row for row in restricted if row["action"] == "auth.sign_out"]
        assert logout["detail"]["identity_id"] == denied["impersonator_id"]
        caplog.clear()
        with pytest.raises(recovery.OrganisationExportError, match="^Non-portable data in audit_events$"):
            recovery.create_export_artifact(db, actor, settings)
        assert db.execute(events.order_by(m.AuditEvent.seq)).mappings().all() == stored
        assert db.get(m.SupportGrant, grant["id"]).ended_at is not None
        assert all(value not in caplog.text for value in (grant["id"], grant["reason"], denied["impersonator_id"],
                                                         "SyntheticPrivateAgent"))

    neighbour = _actor(h, organisation=m.uid(), department=m.uid(), role=INSTALLATION_ADMIN_ROLE)
    artifact, content = _source(engine, neighbour, settings)
    assert grant["id"] not in repr(content) and denied["impersonator_id"] not in repr(content)
    with Session(engine) as db:
        result = recovery.restore_organisation(db, neighbour, settings, artifact)
        assert result["readback_content_sha256"] == artifact["content_sha256"]
        assert result["table_counts"]["sessions"] == result["table_counts"]["support_grants"] == 0


def test_real_revocation_remains_restricted_after_pruning(linked, settings):  # noqa: F811
    peer = linked.seed["people"][1]
    target = linked.get("admin", f"/api/people/{peer}/sessions")["sessions"][0]
    result = linked.command("admin", "session.revoke", {"reason": "Synthetic private reason"},
                            target["id"], target["revision"])
    assert result["session"]["revoked"]
    actor = _actor(linked, role=INSTALLATION_ADMIN_ROLE)
    with Session(linked.app.state.engine) as db:
        bind_organisation(db, actor.organisation_id)
        db.delete(db.get(m.Session, target["id"]))
        db.flush()
        assert db.get(m.Session, target["id"]) is None
        events = db.execute(select(m.AuditEvent.__table__).where(m.AuditEvent.target_id == target["id"])).mappings().all()
        assert {row["action"] for row in events} == {"session.revoke", "auth.session_revoke"}
        for row in events:
            assert row["actor_id"] == actor.identity_id != row["detail"]["identity_id"]
            assert recovery.restricted_export_evidence("audit_events", row)
        history = db.execute(select(m.DefinitionHistory.__table__).where(
            m.DefinitionHistory.object_id == target["id"])).mappings().one()
        assert history["kind"] == "session" and recovery.restricted_export_evidence("definition_history", history)
        receipt = db.execute(select(m.CommandReceipt.__table__).where(
            m.CommandReceipt.command_kind == "session.revoke")).mappings().one()
        assert receipt["result"]["session"]["id"] == target["id"]
        assert recovery.restricted_export_evidence("command_receipts", receipt)
        with pytest.raises(recovery.OrganisationExportError, match="^Non-portable data in audit_events$"):
            recovery.create_export_artifact(db, actor, settings)
