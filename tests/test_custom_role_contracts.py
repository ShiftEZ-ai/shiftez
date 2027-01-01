"""Only reviewed department actions can be delegated, never the roles which normally enable them."""
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api.auth import Actor
from apps.api.commands import authorize_receipt, require_command
from apps.api.errors import Problem
from apps.api.live import command_changes
from apps.api.services import custom_roles
from packages.contracts import schemas as s

STAFF = Actor("staff-id", "department", "organisation", "Synthetic", frozenset({"staff"}), None, "session")
READ, REMIND = "date_sets.read_all", "department_content.remind"
ROLE = {"name": "Holiday records", "capabilities": [READ], "reason": "Seasonal cover"}


def test_approved_actions_are_an_explicit_subset_of_canonical_permissions(monkeypatch):
    assert set(s.CUSTOM_CAPABILITIES) == {READ, REMIND} < s.PERMISSIONS.keys()
    # Restoring a deleted key in place would change the generated permission order for later tests.
    monkeypatch.setattr(s, "PERMISSIONS", {**s.PERMISSIONS, "future.action": ("admin",)})
    for name in s.PERMISSIONS:
        values = [name]
        if name in {READ, REMIND}:
            assert s.CustomRoleInput(**{**ROLE, "capabilities": values}).capabilities == values
        else:
            assert not s.approved_capabilities(values)
            with pytest.raises(ValidationError):
                s.CustomRoleInput(**{**ROLE, "capabilities": values})
    del s.PERMISSIONS[READ]
    assert not s.approved_capabilities([READ, REMIND])
    with pytest.raises(ValidationError):
        s.CustomRoleInput(**ROLE)


@pytest.mark.parametrize("bad", [[], [READ, READ], [READ, "unknown"], [None], [{}], READ, None])
def test_reject_malformed_or_partially_recognised_definitions(bad):
    assert not s.approved_capabilities(bad)
    with pytest.raises(ValidationError):
        s.CustomRoleInput(**{**ROLE, "capabilities": bad})


def test_roles_cannot_supply_a_scope_or_take_a_builtin_name():
    for name in (*s.ROLE_NAMES, *s.ROLE_LABELS.values(), "Ad-min", "ＡＤＭＩＮ", "---"):
        with pytest.raises(ValidationError):
            s.CustomRoleInput(**{**ROLE, "name": name})
    for field in ("department_id", "organisation_id", "role", "identity_id"):
        with pytest.raises(ValidationError):
            s.CustomRoleInput(**ROLE, **{field: "staff"})


def test_assignment_requires_a_finite_positive_period_and_binding_revision():
    payload = dict(reason="Scheduled cover", binding_id="ad87afed-c2e9-4f1f-b460-f9c10bab689a",
                   binding_revision=1, starts_on="2030-01-01", ends_on="2030-01-02")
    assert s.CustomRoleAssignment(**payload).ends_on == date(2030, 1, 2)
    for bad in ({"ends_on": None}, {"ends_on": "2030-01-01"}, {"binding_revision": True}, {"binding_revision": 0}):
        with pytest.raises(ValidationError):
            s.CustomRoleAssignment(**{**payload, **bad})


@pytest.mark.parametrize("context", [{"agent_grant_id": "agent"}, {"support_grant_id": "support"}])
def test_connected_and_support_sessions_cannot_use_custom_authority(context):
    actor = replace(STAFF, **context)
    assert not custom_roles.can_manage(actor, editor=True)
    assert not custom_roles.delegated(None, actor)
    with pytest.raises(Problem, match="current role"):
        require_command(None, actor, s.Command(kind=REMIND))


def test_reminder_grant_never_unlocks_manager_receipts_or_sibling_commands(monkeypatch):
    monkeypatch.setattr(custom_roles, "delegated", lambda db, actor: {REMIND})
    require_command(None, STAFF, s.Command(kind=REMIND))
    authorize_receipt(None, STAFF, SimpleNamespace(command_kind=REMIND, result={"delegated": True}))
    with pytest.raises(Problem, match="current role"):
        authorize_receipt(None, STAFF, SimpleNamespace(command_kind=REMIND, result={"record": {"audience": {}}}))
    for kind in ("role.grant", "custom_role.create", "custom_role.grant", "custom_role.revoke",
                 "workspace.publish", "catalogue.create", "date_set.delete"):
        with pytest.raises(Problem, match="current role"):
            require_command(None, STAFF, s.Command(kind=kind))
    assert READ not in custom_roles.permissions(None, STAFF, editor=False)
    assert STAFF.roles == {"staff"}


def test_management_permission_and_unknown_actions_are_not_commands():
    admin = replace(STAFF, roles=frozenset({"admin"}))
    for kind in ("custom_role.manage", "custom_role.unknown"):
        with pytest.raises(Problem, match="current role"):
            require_command(None, admin, s.Command(kind=kind))


def test_custom_role_changes_invalidate_access_without_disclosing_target_ids():
    for action in ("create", "grant", "revoke"):
        assert command_changes(f"custom_role.{action}", target_id="private") == [{"scope": "access", "id": None}]
