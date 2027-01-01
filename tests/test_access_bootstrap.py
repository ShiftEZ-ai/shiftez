"""Missing Developer access requires the existing audited owner-maintenance path."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from scripts.system_command import apply, maintenance_identity
from tests.governance_support import identity


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_admin_cannot_self_grant_but_owner_can_recover_developer_access(request, backend):
    h = request.getfixturevalue(backend)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['operator']).disabled = True
    payload = {'identity_id': h.seed['identities']['admin'], 'role': 'operator', 'starts_on': '2020-01-01',
               'reason': 'Owner recovery of missing Developer access'}
    denied = h.command('admin', 'role.grant', payload, status=403)
    assert denied['error']['code'] == 'SYSTEM_ROLE_GRANT'
    with transaction(h.app.state.engine, write=True) as db:
        assert db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == payload['identity_id'],
            m.RoleBinding.role == 'operator')) is None
        owner = maintenance_identity(db, m, select)
        department = db.get(m.Department, h.seed['department_id'])
        result = apply(db, owner, department, [{'kind': 'role.grant', 'payload': payload}],
                       'synthetic-owner-recovery', h.settings)[0]
    assert result['record']['role'] == 'operator'
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.correlation_id == 'synthetic-owner-recovery'))
        assert event.action == 'role.grant' and event.detail['maintenance'] is True
        assert db.get(m.CommandReceipt, result['receipt_id']) is not None
    denied = h.command('admin', 'role.grant', {**payload, 'identity_id': h.seed['identities']['staff']}, status=403)
    assert denied['error']['code'] == 'PRIVILEGED_STEP_UP_REQUIRED'
    h.assured_client("admin")
    granted = h.command('admin', 'role.grant', {**payload, 'identity_id': h.seed['identities']['staff']})
    assert granted['record']['role'] == 'operator'


def test_admin_cannot_disable_the_last_auditor(h):
    auditor_id = identity(h, 'sole-auditor', ['auditor'])
    with transaction(h.app.state.engine) as db:
        seeded_auditor = h.seed['identities']['auditor']
        seeded_revision = db.get(m.Identity, seeded_auditor).revision

    # The shared harness has a normal Auditor for role sweeps. Remove that holder through the
    # command boundary after adding the synthetic replacement, so the replacement is sole.
    h.command('admin', 'identity.disable', {'reason': 'Set up sole Auditor regression'}, seeded_auditor, seeded_revision)
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Identity, auditor_id).revision

    refused = h.command('admin', 'identity.disable', {'reason': 'Remove synthetic access'}, auditor_id, revision, status=409)
    assert refused['error']['code'] == 'LAST_AUDITOR'

    second_id = identity(h, 'second-auditor', ['auditor'])
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Identity, auditor_id).revision
    h.command('admin', 'identity.disable', {'reason': 'Remove synthetic access'}, auditor_id, revision)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Identity, auditor_id).disabled is True
        assert db.get(m.Identity, second_id).disabled is False


def test_operator_cannot_revoke_the_last_auditor_but_can_revoke_non_last(h):
    with transaction(h.app.state.engine) as db:
        auditor = db.scalar(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == h.seed['identities']['auditor'],
            m.RoleBinding.department_id == h.seed['department_id'],
            m.RoleBinding.role == 'auditor', m.RoleBinding.revoked.is_(False)))

    refused = h.command('operator', 'role.revoke', {'reason': 'Protect the sole Auditor'},
                        auditor.id, auditor.revision, status=409)
    assert refused['error']['code'] == 'LAST_AUDITOR'

    h.assured_client()
    replacement = h.command('operator', 'role.grant', {
        'identity_id': h.seed['identities']['staff'], 'role': 'auditor', 'starts_on': '2020-01-01',
        'reason': 'Provide Auditor cover before revocation'})['record']
    revoked = h.command('operator', 'role.revoke', {'reason': 'Revoke covered Auditor access'},
                        auditor.id, auditor.revision)
    assert revoked['record']['revoked'] is True
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RoleBinding, replacement['id']).revoked is False


@pytest.mark.parametrize("kind,actor,model", [
    ("role.revoke", "operator", m.RoleBinding), ("identity.disable", "admin", m.Identity),
])
def test_bulk_cannot_remove_both_auditors(h, kind, actor, model):
    holders = [h.seed["identities"]["auditor"], identity(h, "second-auditor", ["auditor"])]
    with transaction(h.app.state.engine) as db:
        rows = [db.get(m.Identity, holder) if model is m.Identity else db.scalar(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == holder, m.RoleBinding.role == "auditor")) for holder in holders]
    reason = {"reason": "Synthetic Auditor handover"}
    items = [{"target_id": row.id, "expected_revision": row.revision, "payload": reason} for row in rows]
    result = h.command(actor, "bulk.apply", {"item_kind": kind, "items": items, **reason}, status=409)
    assert result["error"]["code"] == "LAST_AUDITOR"
    assert result["error"]["details"]["failed_index"] == 1
    with transaction(h.app.state.engine) as db:
        for row in rows:
            saved = db.get(model, row.id)
            assert saved.revision == row.revision
            assert not (saved.disabled if model is m.Identity else saved.revoked)


@pytest.mark.parametrize("role", ["operator", "auditor"])
def test_password_and_freeze_cannot_elevate_system_access(h, role):
    from .governance_support import developer
    reason = {"reason": "Synthetic privileged access"}
    grant = {"identity_id": h.seed["identities"]["staff"], "role": role, "starts_on": "2020-01-01", **reason}
    invite = {"username": "new.person", "email": "new@example.test", "display_name": "New (test)", "roles": [role], **reason}
    actor = developer(h)
    h.assured_client()
    given = h.command("operator", "role.grant", grant)["record"]
    revoked = h.command("operator", "role.revoke", reason, given["id"], given["revision"])["record"]
    for frozen, status, code in [(False, 403, "PRIVILEGED_STEP_UP_REQUIRED"), (True, 503, "PRIVILEGED_WRITES_DISABLED")]:
        if frozen:
            h.assured_client(actor)
        object.__setattr__(h.settings, "privileged_writes_kill_switch", frozen)
        for args in [("role.grant", grant), ("role.restore", reason, revoked["id"], revoked["revision"]), ("account.invite", invite)]:
            assert h.command(actor, *args, status=status)["error"]["code"] == code
    h.command("admin", "role.grant", {**grant, "role": "coordinator"})
    object.__setattr__(h.settings, "privileged_writes_kill_switch", False)
    assert not h.command(actor, "role.restore", reason, revoked["id"], revoked["revision"])["record"]["revoked"]
