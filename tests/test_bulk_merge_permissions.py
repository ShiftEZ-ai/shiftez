"""Bulk reverses preserve the shared Developer permission and credential-recovery boundary."""
from dataclasses import replace
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity
from .test_accounts import (BOTH_DATABASES, PASSWORD, accepted, anonymous, invite, outcome, race_link_acceptance, send,
                            sign_in, token_of, users_file, with_users_file)
from .test_developer_permissions import DEVELOPER_GRANTED
from .test_organisation_isolation import create_sibling_department


REASON = {"reason": "Synthetic explicit-role restore after the dev merge"}


@pytest.mark.usefixtures('branding_editor')
def test_bulk_installation_admin_cannot_grant_after_revoking_own_access(h):
    role = s.INSTALLATION_ADMIN_ROLE
    admin, staff, coordinator = (h.seed['identities'][r] for r in ('admin', 'staff', 'coordinator'))
    first = next(b for b in h.get('admin', '/api/access')['bindings']
                 if b['identity_id'] == admin and b['role'] == role)

    def grant(identity_id):
        return {'item_kind': 'role.grant', 'payload': {
            'identity_id': identity_id, 'role': role, 'starts_on': '2020-01-01', **REASON}}

    revoke = {'item_kind': 'role.revoke', 'target_id': first['id'], 'expected_revision': first['revision'],
              'payload': REASON}
    payload = {'items': [grant(staff), revoke, grant(coordinator)], **REASON}
    refused = h.command('admin', 'bulk.apply', payload, status=(403, 409))
    assert refused['error']['code'] == 'INSTALLATION_ADMIN_REQUIRED'
    assert refused['error']['details']['failed_index'] == 2
    with transaction(h.app.state.engine) as db:
        bindings = list(db.scalars(select(m.RoleBinding).where(m.RoleBinding.role == role)))
        assert [(b.id, b.identity_id, b.revoked) for b in bindings] == [(first['id'], admin, False)]


@pytest.mark.parametrize('role', [s.INSTALLATION_ADMIN_ROLE, s.BILLING_ROLE])
def test_bulk_installation_admin_of_another_department_grants_like_a_single_command(h, role):
    sibling = create_sibling_department(h)['id']
    identity(h, 'two_departments', ['staff'])
    h.client('two_departments')  # signed in here before holding a role in both departments
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['two_departments'], department_id=sibling,
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    h.command('two_departments', 'bulk.apply', {'items': [{'item_kind': 'role.grant', 'payload': {
        'identity_id': h.seed['identities']['staff'], 'role': role, 'starts_on': '2020-01-01', **REASON}}], **REASON})


def test_bulk_developer_cannot_grant_installation_admin_after_revoking_own_access(h):
    operator, staff, coordinator = (h.seed['identities'][r] for r in ('operator', 'staff', 'coordinator'))
    h.assured_client()
    h.command('operator', 'role.grant', {'identity_id': staff, 'role': 'operator',
        'starts_on': '2020-01-01', **REASON})
    first = next(b for b in h.get('operator', '/api/access')['bindings']
                 if b['identity_id'] == operator and b['role'] == 'operator')
    payload = {'items': [
        {'item_kind': 'role.revoke', 'target_id': first['id'], 'expected_revision': first['revision'],
         'payload': REASON},
        {'item_kind': 'role.grant', 'payload': {'identity_id': coordinator, 'role': s.INSTALLATION_ADMIN_ROLE,
         'starts_on': '2020-01-01', **REASON}},
    ], **REASON}
    refused = h.command('operator', 'bulk.apply', payload, status=(403, 409))
    assert refused['error']['code'] == 'INSTALLATION_ADMIN_REQUIRED'
    assert refused['error']['details']['failed_index'] == 1
    with transaction(h.app.state.engine) as db:
        assert not db.get(m.RoleBinding, first['id']).revoked
        assert db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == coordinator,
            m.RoleBinding.role == s.INSTALLATION_ADMIN_ROLE)) is None


def revoked_binding(h, role, target=None):
    target = target or identity(h, "restore_target", ["staff"])
    h.assured_client()
    row = h.command("operator", "role.grant", {
        "identity_id": target, "role": role, "starts_on": "2020-01-01", **REASON})["record"]
    return h.command("operator", "role.revoke", REASON, row["id"], row["revision"])["record"]


def restore_command(row, bulk):
    if bulk:
        return "bulk.apply", {"item_kind": "role.restore", "items": [{"target_id": row["id"],
            "expected_revision": row["revision"], "payload": REASON}], **REASON}, None, None
    return "role.restore", REASON, row["id"], row["revision"]


def restore(h, actor, row, bulk, status=200):
    return h.command(actor, *restore_command(row, bulk), status=status)


@pytest.mark.parametrize("role", sorted(DEVELOPER_GRANTED))
@pytest.mark.parametrize("bulk", [False, True])
def test_explicit_role_restore_requires_developer_not_admin(h, role, bulk):
    row = revoked_binding(h, role)
    refused = restore(h, "admin", row, bulk, status=403)
    assert refused["error"]["code"] == "SYSTEM_ROLE_GRANT"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RoleBinding, row["id"]).revoked
    restore(h, "operator", row, bulk)
    with transaction(h.app.state.engine) as db:
        restored = db.get(m.RoleBinding, row["id"])
        assert not restored.revoked and restored.revision == row["revision"] + 1


@pytest.mark.parametrize("role", sorted(DEVELOPER_GRANTED))
@pytest.mark.parametrize("bulk", [False, True])
def test_explicit_role_restore_uses_current_system_permission_map(h, monkeypatch, role, bulk):
    row = revoked_binding(h, role)
    monkeypatch.setitem(s.PERMISSIONS, "access.system_roles", ("coordinator",))
    refused = restore(h, "operator", row, bulk, status=403)
    assert refused["error"]["code"] in {"FORBIDDEN", "SYSTEM_ROLE_GRANT"}
    h.assured_client("coordinator")
    restore(h, "coordinator", row, bulk)
    with transaction(h.app.state.engine) as db:
        assert not db.get(m.RoleBinding, row["id"]).revoked


@pytest.mark.parametrize("role", sorted(s.EXPLICIT_ROLES))
@pytest.mark.parametrize("purpose", ["invite", "reset"])
@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.usefixtures('branding_editor')
def test_explicit_role_restore_invalidates_open_recovery_links(h, tmp_path, role, purpose, bulk):
    with_users_file(h, tmp_path)
    target = accepted(h) if purpose == "reset" else invite(h)["record"]["id"]
    row = revoked_binding(h, role, target)
    link = h.command("admin", "account.reset_link" if purpose == "reset" else "account.resend", REASON, target)
    public = anonymous(h)
    path = f"/api/account-links/{token_of(link)}"
    assert public.get(path).status_code == 200
    restore(h, "operator", row, bulk)
    assert public.get(path).status_code == 404
    assert public.post(path, json={"password": PASSWORD + " replacement"}).status_code == 404
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.AccountLink, link["link"]["id"])
        assert stored.revoked_at is not None and stored.used_at is None and stored.revision == 2


@pytest.mark.postgres
@pytest.mark.parametrize("change,purpose", [("grant", "invite"), ("bulk restore", "reset"), ("disable", "invite")])
@pytest.mark.parametrize("acceptance_first", [False, True])
def test_link_acceptance_serializes_with_privileged_access_changes(pg, tmp_path, monkeypatch, change, purpose, acceptance_first):
    from apps.api.identity_store import store_for

    h = with_users_file(pg, tmp_path)
    if purpose == "reset":
        target = accepted(h)
    else:
        target = invite(h)["record"]["id"]
    binding = revoked_binding(h, "operator", target) if change == "bulk restore" else None
    link = h.command("admin", "account.reset_link" if purpose == "reset" else "account.resend", REASON, target)
    h.assured_client()
    path = f"/api/account-links/{token_of(link)}"

    def mutate():
        if change == "grant":
            return send(h, "operator", "role.grant",
                {"identity_id": target, "role": "operator", "starts_on": "2020-01-01", **REASON})
        if change == "bulk restore":
            return send(h, "operator", *restore_command(binding, True))
        return send(h, "admin", "identity.disable", REASON, target, 1)

    with anonymous(h) as client:
        accepted_link, changed = race_link_acceptance(monkeypatch, acceptance_first=acceptance_first,
            accept=lambda: client.post(path, json={"password": PASSWORD + " replacement"}), write=mutate)
        acceptance, access_change = accepted_link.result(), changed.result()
    order = ("second", "first") if acceptance_first else ("first", "second")
    assert access_change.status_code == 200, outcome(change, order[0], access_change)
    assert acceptance.status_code == (200 if acceptance_first else 404), outcome("link acceptance", order[1], acceptance)
    with transaction(h.app.state.engine) as db:
        stored = db.get(m.AccountLink, link["link"]["id"])
        assert (stored.used_at is not None) == acceptance_first
        if change != "disable":
            assert (stored.revoked_at is not None) != acceptance_first
        else:
            assert db.get(m.Identity, target).disabled
            account = db.scalar(select(m.Account).where(m.Account.identity_id == target))
            assert store_for(h.settings).get(account.username)["disabled"]


@BOTH_DATABASES
@pytest.mark.parametrize("change", ["grant", "bulk restore", "disable"])
def test_access_change_during_the_own_password_hash_is_not_queued(h, tmp_path, monkeypatch, change):
    """Issue 3226: changing your own password hashes the new one before taking the account lock, so an access change
    for the same person made meanwhile gets that lock within one second instead of timing out behind the hash."""
    from apps.api import identity_store
    from apps.api.identity_store import HASHER
    from apps.api.main import create_app

    h = with_users_file(h, tmp_path)
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, command_lock_timeout_ms=1_000)  # a write still waiting after 1 s gets the busy reply
    h.app = create_app(h.settings)
    target = accepted(h)
    binding = revoked_binding(h, "operator", target) if change == "bulk restore" else None
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Identity, target).revision
    client, status = sign_in(h, "new.person", PASSWORD)
    assert status == 200
    for role in ("operator", "admin"):  # sign in before the hook runs inside the password change request
        h.client(role)
    h.assured_client()
    fresh, changes, real_hash = PASSWORD + " changed", [], identity_store.hash_password

    def access_change():
        if change == "grant":
            return send(h, "operator", "role.grant",
                {"identity_id": target, "role": "operator", "starts_on": "2020-01-01", **REASON})
        if change == "bulk restore":
            return send(h, "operator", *restore_command(binding, True))
        return send(h, "admin", "identity.disable", REASON, target, revision)

    def hash_during_access_change(password):
        if password == fresh:
            changes.append(access_change())
        return real_hash(password)

    monkeypatch.setattr(identity_store, "hash_password", hash_during_access_change)
    changed = client.post("/api/account/password", json={"current_password": PASSWORD, "new_password": fresh})
    assert len(changes) == 1, "the password change did not hash the new password"
    assert changes[0].status_code == 200, outcome(change, "first", changes[0])
    if change == "disable":  # the change then finds its session ended and leaves the password as it was
        assert changed.status_code == 401 and changed.json()["error"]["code"] == "ACCESS_REVOKED", \
            outcome("password change", "second", changed)
    else:
        assert changed.status_code == 200, outcome("password change", "second", changed)
    with transaction(h.app.state.engine) as db:
        audited = db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.password_change",
                                                          m.AuditEvent.target_id == target))
        assert (audited is not None) == (change != "disable")
        assert db.get(m.Identity, target).disabled == (change == "disable")
    stored = users_file(h)["new.person"]
    assert stored["disabled"] == (change == "disable")
    assert HASHER.verify(stored["password"], PASSWORD if change == "disable" else fresh)
