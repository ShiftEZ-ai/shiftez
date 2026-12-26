"""Sign-in management stays within the registering department for unbound identities."""
from datetime import date
import uuid
import pytest

from apps.api import models as m
from apps.api.db import transaction

REASON = "Synthetic sign-in scope check"
pytestmark = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)


def registered_identity(h, *, department_id, subject, actor_id=None):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Identity(issuer="local-development", subject=subject, display_name="Fictional " + subject)
        db.add(row)
        db.flush()
        db.add(m.AuditEvent(
            department_id=department_id,
            actor_id=actor_id or h.seed["identities"]["admin"],
            action="identity.bind",
            target_id=row.id,
            reason="Synthetic sign-in registration",
            detail={},
            correlation_id=str(uuid.uuid4()),
        ))
        return row.id


def other_department(h):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic registration department")
        db.add(row)
        db.flush()
        registrar = m.Identity(
            issuer="local-development",
            subject="synthetic-registration-admin",
            display_name="Fictional registration admin",
        )
        db.add(registrar)
        db.flush()
        db.add(m.RoleBinding(
            identity_id=registrar.id,
            department_id=row.id,
            role="admin",
            starts_on=date(2020, 1, 1),
        ))
        return row.id, registrar.id


def other_organisation(h):
    with transaction(h.app.state.engine, write=True) as db:
        organisation = m.Organisation(name="Synthetic other organisation", timezone="UTC")
        db.add(organisation)
        db.flush()
        department = m.Department(organisation_id=organisation.id, name="Synthetic other department")
        db.add(department)
        db.flush()
        registrar = m.Identity(
            issuer="local-development",
            subject="synthetic-other-registration-admin",
            display_name="Fictional other registration admin",
        )
        db.add(registrar)
        db.flush()
        db.add(m.RoleBinding(
            identity_id=registrar.id,
            department_id=department.id,
            role="admin",
            starts_on=date(2020, 1, 1),
        ))
        return department.id, registrar.id


@pytest.fixture
def account_harness(h, tmp_path):
    from .test_accounts import with_users_file
    return with_users_file(h, tmp_path)


def bulk_disable(h, target, *, role="admin", revision=1, status=200):
    payload = {"items": [{"item_kind": "identity.disable", "target_id": target, "expected_revision": revision}], "reason": REASON}
    preview = h.client(role).post("/api/commands/preview", json={"kind": "bulk.apply", "payload": payload})
    assert preview.status_code == 200, preview.text
    checked = preview.json()
    applied = h.command(role, "bulk.apply", payload,
                        expected_fingerprint=checked["source_fingerprint"], status=status)
    return checked, applied


def test_unbound_sign_in_outside_department_matches_missing_single_and_bulk(h):
    department_id, registrar_id = other_department(h)
    target = registered_identity(h, department_id=department_id, subject="synthetic-other-department")
    missing = "00000000-0000-0000-0000-000000000000"

    target_single = h.command("admin", "identity.disable", {"reason": REASON}, target, status=404)
    target_preview, target_apply = bulk_disable(h, target, revision=None, status=404)
    missing_single = h.command("admin", "identity.disable", {"reason": REASON}, missing, status=404)
    missing_preview, missing_apply = bulk_disable(h, missing, revision=None, status=404)

    assert target_single["error"] == missing_single["error"]
    assert target_preview["items"][0]["issues"] == missing_preview["items"][0]["issues"]
    assert target_apply["error"] == missing_apply["error"]


def test_unbound_sign_in_outside_organisation_matches_missing_for_department_and_organisation_admin(h, branding_editor):
    department_id, registrar_id = other_organisation(h)
    target = registered_identity(h, department_id=department_id, subject="synthetic-other-organisation", actor_id=registrar_id)
    missing = "00000000-0000-0000-0000-000000000000"

    from .governance_support import identity
    identity(h, "department-admin", ["admin"])
    for role in ("department-admin", "admin"):
        target_single = h.command(role, "identity.disable", {"reason": REASON}, target, status=404)
        target_preview, target_apply = bulk_disable(h, target, role=role, revision=None, status=404)
        missing_single = h.command(role, "identity.disable", {"reason": REASON}, missing, status=404)
        missing_preview, missing_apply = bulk_disable(h, missing, role=role, revision=None, status=404)

        assert target_single["error"] == missing_single["error"]
        assert target_preview["items"][0]["issues"] == missing_preview["items"][0]["issues"]
        assert target_apply["error"] == missing_apply["error"]


def test_unbound_sign_in_registered_in_organisation_still_changes_for_organisation_admin(h, branding_editor):
    department_id, _ = other_department(h)
    target = registered_identity(h, department_id=department_id, subject="synthetic-own-organisation")
    single = h.command("admin", "identity.disable", {"reason": REASON}, target, 1)
    assert single["record"]["id"] == target and single["record"]["disabled"] is True
    enabled = h.command("admin", "identity.enable", {"reason": REASON}, target, single["record"]["revision"])
    assert enabled["record"]["disabled"] is False
    bulk_disable(h, target, revision=enabled["record"]["revision"])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Identity, target).disabled is True


def test_unbound_sign_in_registered_in_department_still_changes_single_and_bulk(h):
    target = registered_identity(h, department_id=h.seed["department_id"], subject="synthetic-own-department")
    single = h.command("admin", "identity.disable", {"reason": REASON}, target, 1)
    assert single["record"]["id"] == target and single["record"]["disabled"] is True
    enabled = h.command("admin", "identity.enable", {"reason": REASON}, target, single["record"]["revision"])
    assert enabled["record"]["disabled"] is False

    bulk_disable(h, target, revision=enabled["record"]["revision"])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Identity, target).disabled is True


def test_unbound_account_invite_is_managed_by_the_registering_department(account_harness, h):
    invited = account_harness.command("admin", "account.invite", {
        "display_name": "Synthetic unbound invite",
        "email": "unbound.invite@example.test",
        "username": "unbound.invite",
        "roles": [],
        "reason": REASON,
    })
    target = invited["record"]["id"]
    disabled = account_harness.command("admin", "identity.disable", {"reason": REASON}, target, invited["record"]["revision"])
    assert disabled["record"]["disabled"] is True
