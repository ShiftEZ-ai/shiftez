"""Department-scoped custom roles on ordinary sessions and the restricted PostgreSQL application role."""
from contextlib import closing
from datetime import date, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import custom_roles
from packages.contracts import schemas as s
from .api_command_cases import REASON, custom_role_change
from .test_announcement_receipts import notice
from .test_date_sets_api import date_set
from .test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401

READ, REMIND = "date_sets.read_all", "department_content.remind"
PAGE = "/api/access?custom_roles=true"
DATES = "/api/date-sets?include_inactive=true"
RESOLVED = "/api/date-sets/resolved?start=2026-10-04&end=2026-10-06&include_inactive=true"
REASON_ONLY = {"reason": REASON}


def assign(h, change, *, role=None, status=200, **fields):
    row = role or change.row
    return h.command("admin", "custom_role.grant", {**change.payload, **fields}, row["id"], row["revision"], status=status)


def revoke(h, grant, status=200):
    return h.command("admin", "custom_role.revoke", REASON_ONLY, grant["id"], grant["revision"], status=status)


def test_read_grant_changes_only_one_action_and_is_audited(tenants):  # noqa: F811
    h, owner, other, sibling = tenants
    staff_before = h.get("staff", "/api/me")
    inactive = date_set(h, active=False)
    h.get("staff", DATES, status=403)
    h.get("staff", RESOLVED, status=403)
    h.get("admin", PAGE, status=403)
    assert "custom_role.manage" not in h.get("admin", "/api/me")["permissions"]
    change = custom_role_change(h, "custom_role.grant")
    assert "custom_role.manage" in h.get("admin", "/api/me")["permissions"]
    grant = assign(h, change)["record"]
    assert assign(h, change, status=409)["error"]["code"] == "GRANT_OVERLAP"
    assert h.get("admin", PAGE) == {"capabilities": list(s.CUSTOM_CAPABILITIES), "roles": [change.row], "grants": [grant]}
    assert h.get("admin", PAGE + "&offset=1")["grants"] == []
    staff = h.get("staff", "/api/me")
    assert staff["roles"] == staff_before["roles"]
    assert set(staff["permissions"]) == set(staff_before["permissions"]) | {READ}
    assert inactive["id"] in {r["id"] for r in h.get("staff", DATES)["date_sets"]}
    assert inactive["id"] in {r["set_id"] for r in h.get("staff", RESOLVED)}
    h.get("staff", PAGE, status=403)
    h.get("staff", "/api/access", status=403)
    h.command("staff", REMIND, REASON_ONLY, status=403)
    h.command("staff", "date_set.delete", REASON_ONLY, inactive["id"], inactive["revision"], status=403)
    h.command("staff", "custom_role.revoke", REASON_ONLY, grant["id"], grant["revision"], status=403)
    h.get(OTHER + "staff", DATES, status=403)
    assert READ not in h.get(OTHER + "staff", "/api/me")["permissions"]
    with transaction(owner) as db:
        bindings = [db.scalar(select(m.RoleBinding.id).where(m.RoleBinding.department_id == department))
                    for department in (other["department_id"], sibling["id"])]
    for foreign in bindings:
        assert foreign
        assign(h, change, binding_id=foreign, status=404)
    assert revoke(h, grant)["record"]["revoked"] is True
    assert revoke(h, grant, status=409)["error"]["code"] == "STALE_REVISION"
    h.get("staff", DATES, status=403)
    assert h.get("staff", "/api/me")["permissions"] == staff_before["permissions"]
    assert inactive["id"] in {r["id"] for r in h.get("coordinator", DATES)["date_sets"]}
    with transaction(owner) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.in_(
            ("custom_role.create", "custom_role.grant", "custom_role.revoke")))))
        assert sorted((e.action, e.target_id) for e in events) == [
            ("custom_role.create", change.target), ("custom_role.grant", grant["id"]), ("custom_role.revoke", grant["id"])]
        for event in events:
            assert (event.organisation_id, event.department_id) == (h.seed["organisation_id"], h.seed["department_id"])
            assert event.actor_id == h.seed["identities"]["admin"] and event.reason == REASON
            assert event.outcome == "success" and event.schema_version == 1 and event.request_id and event.trace_id
            assert event.after_summary["fields"] == [row["field"] for row in event.detail["changes"]]


def test_reminder_is_audience_limited_and_replay_rechecks_live_grant(tenants, monkeypatch):  # noqa: F811
    h, owner, _, _ = tenants
    change = custom_role_change(h, "custom_role.grant")
    role = h.command("admin", "custom_role.create", {"name": "Notice helper", "capabilities": [REMIND], **REASON_ONLY})["record"]
    now = date.fromisoformat(change.payload["starts_on"])
    start, end = now + timedelta(days=1), now + timedelta(days=2)
    grant = assign(h, change, role=role, starts_on=start.isoformat(), ends_on=end.isoformat())["record"]
    row = notice(h, {"roles": ["staff"]}, notify=True)
    hidden = notice(h, {"roles": ["admin"]}, name="Managers only")
    key = str(uuid4())

    def remind(status=200):
        return h.command("staff", REMIND, REASON_ONLY, row["id"], row["revision"], status=status, key=key)

    remind(403)
    monkeypatch.setattr(custom_roles, "today", lambda db, department: start)
    h.get("staff", DATES, status=403)
    h.command("staff", REMIND, REASON_ONLY, hidden["id"], hidden["revision"], status=404)
    h.get("staff", f"/api/content/{row['id']}/receipts", status=403)
    reply = remind()
    assert reply["delegated"] is True and not {"record", "reminded", "audience", "queued"} & reply.keys()
    assert remind()["receipt_id"] == h.committed("staff", key)["receipt_id"] == reply["receipt_id"]
    with transaction(owner) as db:
        rows = list(db.scalars(select(m.Outbox).where(m.Outbox.event_key.startswith("announcement-reminder:"))))
        assert [item.payload["content_id"] for item in rows] == [row["id"]]
    monkeypatch.setattr(custom_roles, "today", lambda db, department: end)
    assert REMIND not in h.get("staff", "/api/me")["permissions"]
    h.get("staff", "/api/commands/" + key, status=403)
    remind(403)
    monkeypatch.setattr(custom_roles, "today", lambda db, department: start)
    revoke(h, grant)
    h.get("staff", "/api/commands/" + key, status=403)
    remind(403)


def test_reinstating_staff_needs_fresh_delegation_and_invalid_stored_actions_fail_closed(h):
    change = custom_role_change(h, "custom_role.grant")
    assign(h, change)
    binding_id = change.payload["binding_id"]
    removed = h.command("admin", "role.revoke", REASON_ONLY, binding_id, change.payload["binding_revision"])["record"]
    restored = h.command("admin", "role.restore", REASON_ONLY, binding_id, removed["revision"])["record"]
    h.get("staff", DATES, status=403)
    assert assign(h, change, status=409)["error"]["code"] == "STALE_REVISION"
    assign(h, change, binding_revision=restored["revision"])
    h.get("staff", DATES)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.CustomRole, change.target).capabilities = [READ, "role.grant"]
    h.get("staff", DATES, status=403)
    assert assign(h, change, status=409)["error"]["code"] == "INVALID_ROLE"


def test_other_organisation_manages_only_its_own_rows_and_database_rejects_mixed_keys(tenants):  # noqa: F811
    h, owner, other, sibling = tenants
    change = custom_role_change(h, "custom_role.grant")
    grant = assign(h, change)["record"]
    here, there = h.seed["organisation_id"], other["organisation_id"]
    admin, staff = OTHER + "admin", OTHER + "staff"
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(department_id=other["department_id"], identity_id=other["identities"][admin],
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
        day = custom_roles.today(db, other["department_id"])
        foreign_binding = db.scalar(select(m.RoleBinding.id).where(
            m.RoleBinding.identity_id == other["identities"][staff], m.RoleBinding.role == "staff"))
        adjacent = db.scalar(select(m.RoleBinding.id).where(m.RoleBinding.department_id == sibling["id"]))
    assert h.get(admin, PAGE)["roles"] == []
    h.command(admin, "custom_role.revoke", REASON_ONLY, grant["id"], grant["revision"], status=404)
    second = h.command(admin, "custom_role.create", {**REASON_ONLY, "name": change.row["name"], "capabilities": [READ]})["record"]
    payload = {**change.payload, "binding_id": foreign_binding,
               "starts_on": day.isoformat(), "ends_on": (day + timedelta(days=1)).isoformat()}
    h.command(admin, "custom_role.grant", payload, change.target, change.revision, status=404)
    own = h.command(admin, "custom_role.grant", payload, second["id"], second["revision"])["record"]
    h.get(staff, DATES)
    assert h.get(admin, PAGE)["grants"] == [own]
    assert h.get("admin", PAGE)["grants"] == [grant]
    revoke(h, own, status=404)
    engine = h.app.state.engine
    fields = dict(organisation_id=here, department_id=h.seed["department_id"], role_id=change.target,
                  binding_id=grant["binding_id"], binding_revision=grant["binding_revision"],
                  starts_on=date(2031, 1, 1), ends_on=date(2031, 2, 1))
    with transaction(engine, write=True) as db:
        bind_organisation(db, here)
        for mixed in ({"binding_id": foreign_binding}, {"binding_id": adjacent}, {"role_id": second["id"]},
                      {"department_id": sibling["id"], "binding_id": adjacent}):
            with pytest.raises(IntegrityError), db.begin_nested():
                db.add(m.CustomRoleGrant(**{**fields, **mixed}))
                db.flush()
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(m.CustomRole(organisation_id=here, department_id=other["department_id"], name="Mixed", capabilities=[READ]))
            db.flush()
    if engine.dialect.name == "postgresql":
        for scope, expected_roles, expected_grants in (
            (None, [], []), (here, [change.target], [grant["id"]]), (there, [second["id"]], [own["id"]]),
        ):
            with transaction(engine, write=True) as db:
                if scope:
                    bind_organisation(db, scope)
                assert list(db.scalars(select(m.CustomRole.id))) == expected_roles
                assert list(db.scalars(select(m.CustomRoleGrant.id))) == expected_grants
                if scope != here:
                    for row in (m.CustomRole(organisation_id=here, department_id=fields["department_id"],
                                             name="Out of scope", capabilities=[READ]), m.CustomRoleGrant(**fields)):
                        with pytest.raises(DBAPIError) as error, db.begin_nested():
                            db.add(row)
                            db.flush()
                        assert error.value.orig.sqlstate == "42501"


def test_same_staff_identity_does_not_take_grants_to_another_department(tenants):  # noqa: F811
    from .test_organisation_isolation_background import signed_in

    h, owner, other, sibling = tenants
    change = custom_role_change(h, "custom_role.grant")
    assign(h, change)
    scopes = (sibling["id"], other["department_id"])
    with transaction(owner, write=True) as db:
        for department in scopes:
            db.add(m.RoleBinding(department_id=department, identity_id=h.seed["identities"]["staff"],
                                 role="staff", starts_on=date(2020, 1, 1)))
    for department in (*scopes, h.seed["department_id"]):
        with closing(signed_in(h, "staff", department)) as client:
            assert client.get(DATES).status_code == (200 if department == h.seed["department_id"] else 403)


def test_assignment_needs_live_staff_within_binding_dates_and_manager_receipts_require_current_authority(h):
    change = custom_role_change(h, "custom_role.grant")
    day = date.fromisoformat(change.payload["starts_on"])
    with transaction(h.app.state.engine, write=True) as db:
        staff = db.get(m.RoleBinding, change.payload["binding_id"])
        staff.ends_on = day + timedelta(days=2)
        admin = db.scalar(select(m.RoleBinding.id).where(
            m.RoleBinding.identity_id == h.seed["identities"]["admin"], m.RoleBinding.role == "admin"))
    assert assign(h, change, binding_id=admin, status=409)["error"]["code"] == "INVALID_RECIPIENT"
    assert assign(h, change, status=422)["error"]["code"] == "INVALID_PERIOD"
    assert assign(h, change, starts_on=(day - timedelta(days=1)).isoformat(),
                  ends_on=(day + timedelta(days=1)).isoformat(), status=422)["error"]["code"] == "INVALID_PERIOD"
    key = str(uuid4())
    data = {**change.payload, "ends_on": (day + timedelta(days=2)).isoformat()}
    granted = h.command("admin", "custom_role.grant", data, change.target, change.revision, key=key)
    assert h.committed("admin", key)["record"] == granted["record"]
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.role == s.INSTALLATION_ADMIN_ROLE)).revoked = True
    h.get("admin", "/api/commands/" + key, status=403)
    h.command("admin", "custom_role.grant", data, change.target, change.revision, key=key, status=403)
    revoke(h, granted["record"], status=403)
