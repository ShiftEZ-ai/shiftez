"""Maintenance commands use the same account permissions, receipts and audit as the API."""
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE
from scripts.system_command import apply, maintenance_identity
from .test_accounts import PASSWORD, anonymous, token_of, with_users_file
from .test_developer_permissions import DEVELOPER_GRANTED
from .test_policy_transition_approvals import active, settings


@pytest.mark.parametrize("kind", ["account.resend", "account.revoke_invite", "account.end_sessions"])
def test_maintenance_does_not_add_system_role_to_other_account_commands(h, monkeypatch, kind):
    from apps.api import commands

    actors = []

    def capture(db, actor, command, settings):
        actors.append(actor)
        return {}

    monkeypatch.setattr(commands, "dispatch", capture)
    with transaction(h.app.state.engine, write=True) as db:
        identity = maintenance_identity(db, m, select)
        department = db.get(m.Department, h.seed["department_id"])
        command = {"kind": kind, "payload": {"reason": "Synthetic maintenance authority check"}}
        result = apply(db, identity, department, [command], "synthetic-maintenance-authority", h.settings)[0]
        assert actors[0].roles == frozenset(commands.command_roles(s.Command.model_validate(command)))
        assert not actors[0].permits(*s.PERMISSIONS["access.system_roles"])
        assert db.get(m.CommandReceipt, result["receipt_id"]).required_roles == ["admin"]


@pytest.mark.parametrize("role", sorted(DEVELOPER_GRANTED))
@pytest.mark.parametrize("permission_roles", [s.PERMISSIONS["access.system_roles"], ("auditor",)])
def test_maintenance_invites_and_resets_explicit_roles_from_permission_map(h, tmp_path, monkeypatch, role, permission_roles):
    with_users_file(h, tmp_path)
    monkeypatch.setitem(s.PERMISSIONS, "access.system_roles", permission_roles)

    def maintenance(kind, payload, target=None):
        with transaction(h.app.state.engine, write=True) as db:
            identity = maintenance_identity(db, m, select)
            department = db.get(m.Department, h.seed["department_id"])
            return apply(db, identity, department, [{"kind": kind, "payload": payload, "target_id": target}],
                         "synthetic-maintenance-accounts", h.settings)[0]

    invited = maintenance("account.invite", {"display_name": "Maintenance invite (test)",
        "email": "maintenance@example.test", "username": "maintenance.invite", "roles": [role],
        "reason": "Synthetic maintenance invitation"})
    target = invited["record"]["id"]
    with anonymous(h) as client:
        accepted = client.post(f"/api/account-links/{token_of(invited)}", json={"password": PASSWORD})
        assert accepted.status_code == 200, accepted.text
        reset = maintenance("account.reset_link", {"reason": "Synthetic maintenance recovery"}, target)
        accepted = client.post(f"/api/account-links/{token_of(reset)}", json={"password": PASSWORD + " replacement"})
        assert accepted.status_code == 200, accepted.text
    with transaction(h.app.state.engine) as db:
        identity = maintenance_identity(db, m, select)
        assert identity.disabled and identity.password_hash is None
        assert not list(db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == identity.id)))
        assert db.scalar(select(m.RoleBinding.role).where(m.RoleBinding.identity_id == target)) == role
        department = db.get(m.Department, h.seed["department_id"])
        for result, action, target_id, fields in (
            (invited, "account.invite", None, ["display_name", "email", "reason", "roles", "username"]),
            (reset, "account.reset_link", target, ["reason"]),
        ):
            receipt = db.get(m.CommandReceipt, result["receipt_id"])
            assert receipt.actor_id == identity.id and receipt.command_kind == action
            assert "one_time_link" not in receipt.result
            assert receipt.result == {key: value for key, value in result.items() if key != "one_time_link"}
            audit = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == action)).one()
            assert audit.actor_id == identity.id
            assert audit.department_id == receipt.department_id == department.id
            assert audit.organisation_id == department.organisation_id
            assert audit.request_id == audit.trace_id == audit.correlation_id == "synthetic-maintenance-accounts"
            assert audit.ip_address is audit.user_agent is audit.support_grant_id is audit.impersonator_id is None
            assert (audit.schema_version, audit.outcome) == (1, "success")
            assert (audit.target_type, audit.target_id) == ("account" if target_id else None, target_id)
            assert audit.detail == {"maintenance": True, "receipt_id": receipt.id, "payload_fields": fields}
            assert audit.before_summary is audit.after_summary is None
            assert token_of(result) not in json.dumps([receipt.result, audit.detail, audit.reason])


def test_maintenance_records_pending_retirement_without_changing_the_receipt(h):
    rule = active(h)
    settings(h, 2)
    command = {"kind": "policy.retire", "target_id": rule["id"], "expected_revision": rule["revision"],
               "payload": {"reason": "Synthetic retirement vote"}}
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        actor_id = h.seed["identities"]["approver"]
        [result] = apply(db, db.get(m.Identity, actor_id), department, [command], "host-vote", h.settings)
    assert result["approval"]["complete"] is False
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.correlation_id == "host-vote")).one()
        receipt = db.get(m.CommandReceipt, result["receipt_id"])
        assert event.action == "policy.retire_pending" and event.target_id == rule["id"]
        assert event.actor_id == receipt.actor_id == actor_id
        assert event.detail == {"maintenance": True, "receipt_id": receipt.id, "payload_fields": ["reason"]}
        assert receipt.command_kind == "policy.retire" and receipt.result == result


def test_unregistered_maintenance_action_rolls_back_the_batch(h, monkeypatch):
    monkeypatch.delitem(AUDIT_ACTION_CATALOGUE, "rule.propose")
    name = "Synthetic rolled back programme"
    commands = [
        {"kind": "catalogue.create", "payload": {"catalogue": "programmes", "reason": "Synthetic setup",
                                                "value": {"name": name, "starts_on": "2020-01-01"}}},
        {"kind": "rule.propose", "payload": {"catalogue_id": "duties_per_month", "reason": "Synthetic proposal",
                                           "lines": [{"id": m.uid(), "numbers": {"max": {"value": 18}}}]}},
    ]
    with pytest.raises(ValueError, match="Register 'rule.propose'"):
        with transaction(h.app.state.engine, write=True) as db:
            identity = maintenance_identity(db, m, select)
            actor_id = identity.id
            department = db.get(m.Department, h.seed["department_id"])
            apply(db, identity, department, commands, "host-rollback", h.settings)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Programme).where(m.Programme.name == name)) is None
        assert db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.actor_id == actor_id)) is None
        assert db.scalar(select(m.AuditEvent).where(m.AuditEvent.correlation_id == "host-rollback")) is None
