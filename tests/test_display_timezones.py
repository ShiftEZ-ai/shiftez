"""Display preferences use the tenant command boundary, never the rota's timezone."""
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import audit_log, display_timezones, hierarchical_settings as hierarchy
from packages.contracts import schemas as s
from .conftest import TEST_PASSWORD, grant_branding_editor
from .test_hierarchical_settings import _active_floor, _login
from .test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401
from .test_platform_organisations import harbour, platform  # noqa: F401
from .test_support_access import inside  # noqa: F401

PATH = "/api/settings/timezone"
ZONE = "Etc/GMT-11"
OTHER_ZONE = "Etc/GMT+9"
REASON = "Change the display clock"


def read(h, scope="user", ident=None, role="admin", status=200):
    query = f"?scope_type={scope}" + (f"&scope_id={ident}" if ident else "")
    return h.get(role, PATH + query, status=status)


def save(h, scope, ident, value, revision=1, role="admin", status=200, **options):
    return h.command(role, "settings.override", {
        "scope_type": scope, "scope_id": ident, "state": "override" if value else "inherit",
        "value": value, "reason": REASON,
    }, h.seed["department_id"], revision, status=status, **options)


@pytest.mark.parametrize("bad", [
    {"scope_type": "system"}, {"scope_type": "team"}, {"scope_type": "site"},
    {"setting_key": "default_timezone"}, {"state": "locked", "compliance_floor_id": m.uid()},
    {"state": "inherit"}, {"value": None}, {"value": "Not/AZone"}, {"organisation_id": m.uid()},
])
def test_display_timezone_contract_is_tenant_only(bad):
    payload = dict(scope_type="user", scope_id=m.uid(), value=ZONE, state="override", reason=REASON)
    assert s.DisplayTimezoneInput.model_validate(payload).value == ZONE
    with pytest.raises(ValidationError):
        s.DisplayTimezoneInput.model_validate({**payload, **bad})


def test_undo_contract_cannot_supply_any_setting_fields():
    inverse = dict(scope_type="user", scope_id=m.uid(), undo_of=m.uid(), reason=REASON)
    assert s.DisplayTimezoneUndo.model_validate(inverse).undo_of == inverse["undo_of"]
    for field, value in (("value", ZONE), ("state", "locked"), ("setting_key", "timezone"),
                         ("locked_by", "system:system"), ("compliance_floor_id", m.uid())):
        with pytest.raises(ValidationError):
            s.DisplayTimezoneUndo.model_validate({**inverse, field: value})


def test_read_scopes_need_a_bound_personal_reader_and_no_database_queries():
    admin = Actor(m.uid(), m.uid(), m.uid(), "Synthetic", frozenset({"admin"}), None, m.uid())
    db = SimpleNamespace(info={"workspace_actor": admin})
    assert set(display_timezones.read_scopes(db, admin, True)) == set(get_args(s.TenantSettingScope))
    for role, expected in [("admin", ["department", "location", "user"]),
                           ("coordinator", ["department", "location", "user"]), ("staff", ["user"])]:
        actor = replace(admin, roles=frozenset({role}))
        db.info["workspace_actor"] = actor
        assert sorted(display_timezones.read_scopes(db, actor, False)) == expected

    support = replace(admin, support_grant_id=m.uid())
    db.info["workspace_actor"] = support
    assert display_timezones.read_scopes(db, support, True) == ["department", "location"]
    for scope in ("organisation", "user"):
        with pytest.raises(Problem) as denied:
            display_timezones.authorize(db, support, scope, None)
        assert denied.value.status == 403

    for actor in (admin, replace(admin, agent_grant_id=m.uid()), replace(admin, session_id=""),
                  replace(admin, roles=frozenset({s.BILLING_ROLE}))):
        db.info["workspace_actor"] = replace(admin, session_id=m.uid()) if actor is admin else actor
        assert display_timezones.read_scopes(db, actor, True) == []
        for scope in get_args(s.TenantSettingScope):
            with pytest.raises(Problem) as denied:
                display_timezones.authorize(db, actor, scope, None)
            assert denied.value.status == 403


@pytest.mark.parametrize(("role", "editor", "expected"), [
    ("staff", False, ["user"]), (s.BILLING_ROLE, False, []),
    ("coordinator", False, ["department", "location", "user"]),
    ("admin", False, ["department", "location", "user"]),
    ("admin", True, ["department", "location", "organisation", "user"]),
])
def test_read_scopes_match_get_for_current_records(h, role, editor, expected):
    if editor:
        grant_branding_editor(h)
    me = h.get(role, "/api/me")
    assert me["can_edit_organisation_settings"] is editor
    assert sorted(me["display_timezone_read_scopes"]) == expected
    for scope in get_args(s.TenantSettingScope):
        ident = h.seed["locations"][0] if scope == "location" else None
        result = read(h, scope, ident, role, status=200 if scope in expected else 403)
        if scope in expected:
            assert result["requested_scope_type"] == scope
            editable = scope == "user" or role == "admin"
            assert result["allowed_actions"] == (["override", "inherit"] if editable else [])


def test_roles_and_scope_controls(h):
    org, dept, location = h.seed["organisation_id"], h.seed["department_id"], h.seed["locations"][0]
    read(h, "organisation", status=403)
    save(h, "organisation", org, ZONE, status=403)
    read(h, "department", role="staff", status=403)
    save(h, "department", dept, ZONE, role="staff", status=403)
    read(h, "location", location, role="staff", status=403)
    for scope, ident in (("department", dept), ("location", location)):
        assert read(h, scope, ident, "coordinator")["allowed_actions"] == []
        save(h, scope, ident, ZONE, role="coordinator", status=403)
    read(h, "location", status=422)
    read(h, "user", h.seed["identities"]["staff"], status=404)
    save(h, "user", h.seed["identities"]["staff"], ZONE, status=404)
    save(h, "department", dept, ZONE, revision=None, status=428)
    for query in ("scope_type=team", "scope_type=system", "identity_id=" + org, "scope_type=user&scope_type=location"):
        h.get("admin", PATH + "?" + query, status=422)
    body = {"scope_type": "department", "scope_id": dept, "state": "override", "value": ZONE, "reason": REASON}
    h.command("admin", "settings.override", body, m.uid(), 1, status=404)
    h.command("admin", "settings.override", {**body, "scope_type": "system"}, dept, 1, status=422)
    h.command("admin", "settings.override", {**body, "state": "locked"}, dept, 1, status=422)
    assert read(h, "department")["requested_state"] is None


def test_support_reads_the_department_clock_and_no_personal_or_organisation_setting(inside):
    _, organisation, admin, _, support = inside
    me = admin.get("/api/me").json()
    dept = me["department"]["id"]
    for scope, ident, value in (("department", dept, ZONE), ("user", me["identity_id"], OTHER_ZONE)):
        saved = admin.post("/api/commands", headers={"idempotency-key": str(uuid4())}, json={
            "kind": "settings.override", "target_id": dept, "expected_revision": 1,
            "payload": {"scope_type": scope, "scope_id": ident, "state": "override", "value": value, "reason": REASON}})
        assert saved.status_code == 200, saved.text
    seen = support.get("/api/me").json()
    assert seen["support"] and seen["display_timezone_read_scopes"] == ["department", "location"]
    shown = support.get(PATH)
    assert shown.status_code == 200, shown.text
    assert shown.json() == support.get(PATH, params={"scope_type": "department"}).json()
    assert (shown.json()["requested_scope_type"], shown.json()["requested_scope_id"]) == ("department", dept)
    assert shown.json()["value"] == seen["display_timezone"] == ZONE and shown.json()["allowed_actions"] == []
    for params in ({"scope_type": "user"}, {"scope_type": "user", "scope_id": me["identity_id"]},
                   {"scope_type": "organisation"}, {"scope_type": "organisation", "scope_id": organisation}):
        refused = support.get(PATH, params=params)
        assert refused.status_code == 403 and refused.json()["error"]["code"] == "FORBIDDEN"


def test_undo_that_removes_a_setting_keeps_its_value_and_removal_as_evidence(h):
    dept = h.seed["department_id"]
    change = save(h, "department", dept, ZONE)
    undone = h.command("admin", "settings.override", change["previous"], dept, 2)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.HierarchicalSetting, change["setting_id"]) is None
        made, removed = (db.get(m.CommandReceipt, result["receipt_id"]).result["_timezone_previous"]
                         for result in (change, undone))
        assert made["before"] is None and made["after"] == removed["before"] and removed["after"] is None
        assert (removed["before"]["state"], removed["before"]["value"]) == ("override", ZONE)
        history = db.scalars(select(m.DefinitionHistory).filter_by(kind="timezone", object_id=dept)).one()
        assert history.object_revision == 3 and history.actor_id == h.seed["identities"]["admin"]
        assert history.snapshot == {"removed_setting_id": change["setting_id"], "scope_type": "department"}
        events = db.scalars(select(m.AuditEvent).filter_by(target_id=change["setting_id"])).all()
        assert sorted(event.action for event in events) == ["settings.override", "settings.reset"]


def configure_organisation(h, installation):
    grant_branding_editor(h)
    authorise = _login(h)
    with transaction(h.app.state.engine, write=True) as db:
        if installation:
            hierarchy.platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                      setting_key="timezone", state="override", value=installation,
                                      updated_by=authorise(db).identity_id)
        db.get(m.Organisation, h.seed["organisation_id"]).timezone = ZONE


@pytest.mark.parametrize("installation", [None, OTHER_ZONE])
@pytest.mark.parametrize("value", [None, "UTC"])
def test_first_organisation_undo_restores_live_legacy_and_advances_revision(h, installation, value):
    configure_organisation(h, installation)
    org, dept = h.seed["organisation_id"], h.seed["department_id"]
    original = read(h, "organisation")
    changed = save(h, "organisation", org, value)
    inverse = changed["previous"]
    assert inverse["undo_of"] == changed["receipt_id"]
    undone = h.command("admin", "settings.override", inverse, dept, 2)
    assert undone["setting"] == {**original, "revision": 3}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, org).timezone = "Europe/London"
    assert read(h, "organisation") == {**original, "revision": 3, "value": "Europe/London"}
    assert h.get("staff", "/api/me")["display_timezone"] == "Europe/London"
    for stale in (1, 2):
        assert save(h, "organisation", org, ZONE, stale, status=409)["error"]["code"] == "STALE_REVISION"
    assert h.command("admin", "settings.override", inverse, dept, 3, status=409)["error"]["code"] == "STALE_REVISION"
    redone = h.command("admin", "settings.override", undone["previous"], dept, 3)
    assert redone["setting"]["revision"] == 4
    assert redone["setting"]["value"] == (value or installation or "Europe/London")
    assert redone["setting"]["requested_state"] == changed["setting"]["requested_state"]


@pytest.mark.parametrize("installation", [None, OTHER_ZONE])
@pytest.mark.parametrize("prior", [False, True])
def test_organisation_reset_preserves_legacy_or_inherits_installation(h, installation, prior):
    configure_organisation(h, installation)
    org, dept = h.seed["organisation_id"], h.seed["department_id"]
    original = h.get("admin", "/api/me")["organisation"]
    first = read(h, "organisation")
    assert (first["value"], first["legacy_fallback"], first["requested_state"]) == (ZONE, True, None)
    if prior:
        first = save(h, "organisation", org, "UTC")["setting"]
        assert first["value"] == "UTC" and not first["legacy_fallback"]
    change = save(h, "organisation", org, None, first["revision"])
    result = change["setting"]
    assert result == read(h, "organisation")
    assert result["requested_state"] == "inherit"
    assert result["legacy_fallback"] == (installation is None)
    assert result["source"] == ("system:system" if installation else f"organisation:{org}")
    assert result["inherited_from"] == ("system:system" if installation else None)
    me = h.get("staff", "/api/me")
    assert me["display_timezone"] == result["value"] == (installation or ZONE)
    assert me["organisation"] == original
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).filter_by(action="organisation.timezone.reset", target_id=change["setting_id"])).one()
        assert (event.actor_id, event.department_id, event.organisation_id) == (h.seed["identities"]["admin"], dept, org)
        assert event.detail["scope_type"] == "organisation" and event.detail["scope_id"] == org
        assert event.detail["receipt_id"] == change["receipt_id"]
    assert h.get("admin", "/api/audit?group=organisation")["events"][0]["action"] == "organisation.timezone.reset"
    undone = h.command("admin", "settings.override", change["previous"], dept, result["revision"])
    assert undone["setting"] == {**first, "revision": result["revision"] + 1}
    assert h.get("admin", "/api/me")["organisation"] == original


def test_location_is_scoped_and_does_not_select_a_location_for_users(h):
    location, dept = h.seed["locations"][0], h.seed["department_id"]
    first = save(h, "department", dept, ZONE)["setting"]
    assert first["scope_type"] == "department" and first["overridden_at"]
    before = read(h, "location", location)
    assert before["requested_scope_type"] == "location" and before["scope_type"] == "organisation"
    assert read(h, "location", location)["allowed_actions"] == ["override", "inherit"]
    changed = save(h, "location", location, OTHER_ZONE)["setting"]
    assert changed == read(h, "location", location)
    assert (changed["source"], changed["value"]) == (f"location:{location}", OTHER_ZONE)
    assert h.get("staff", "/api/me")["display_timezone"] == ZONE
    assert save(h, "location", location, None, changed["revision"])["setting"]["value"] == before["value"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, location).active = False
    assert "location" in h.get("admin", "/api/me")["display_timezone_read_scopes"]
    read(h, "location", location, status=404)
    save(h, "location", location, ZONE, status=404)


def test_self_override_reload_reset_undo_receipt_and_atomic_audit(h):
    dept, person = h.seed["department_id"], h.seed["identities"]["staff"]
    save(h, "department", dept, OTHER_ZONE)
    inherited = h.get("staff", PATH)
    assert inherited["inherited_from"] == inherited["source"] == f"department:{dept}"
    assert inherited["requested_scope_id"] == person and inherited["requested_state"] is None
    key = str(uuid4())
    change = save(h, "user", person, ZONE, role="staff", key=key)
    replay = save(h, "user", person, ZONE, role="staff", key=key)
    assert change["receipt_id"] == replay["receipt_id"]
    for result in (change, replay, h.committed("staff", key)):
        assert "_timezone_previous" not in result and result["previous"] == change["previous"]
    saved = change["setting"]
    assert saved == h.get("staff", PATH)
    assert saved["revision"] == 2 and saved["inherited_from"] is None
    assert datetime.fromisoformat(saved["overridden_at"]).tzinfo == UTC
    assert change["inputs_moved"] is False
    assert h.get("staff", "/api/me")["display_timezone"] == ZONE
    assert h.get("admin", "/api/me")["display_timezone"] == OTHER_ZONE
    stale = save(h, "user", person, None, role="staff", status=409)
    assert stale["error"]["code"] == "STALE_REVISION"
    assert h.get("staff", PATH) == saved
    reset = h.command("staff", "settings.override", change["previous"], dept, saved["revision"])
    assert reset["setting"]["value"] == OTHER_ZONE
    assert reset["setting"]["requested_state"] is None
    assert h.get("staff", "/api/me")["display_timezone"] == OTHER_ZONE
    h.command("staff", "settings.override", reset["previous"], dept, reset["setting"]["revision"])
    assert h.get("staff", PATH)["value"] == ZONE
    with transaction(h.app.state.engine) as db:
        events = db.scalars(select(m.AuditEvent).filter_by(target_id=change["setting_id"])).all()
        assert sorted(event.action for event in events) == ["settings.override", "settings.override", "settings.reset"]
        for event in events:
            assert event.outcome == "success" and event.schema_version == 1 and event.request_id
            assert event.actor_id == person and event.detail["scope_id"] == person
            assert event.detail["scope_type"] == "user" and event.detail["setting_key"] == "timezone"
            assert event.before_summary == event.after_summary == {"fields": ["state", "revision"]}
            assert ZONE not in str(event.detail) and OTHER_ZONE not in str(event.detail)


def test_a_failed_audit_rolls_back_both_preference_and_receipt(h, monkeypatch):
    key = str(uuid4())
    original = h.get("staff", PATH)

    def refuse(*args, **kwargs):
        raise Problem(409, "AUDIT_REFUSED", "Synthetic failure during audit")

    monkeypatch.setattr(audit_log, "command_event", refuse)
    failed = save(h, "user", original["requested_scope_id"], ZONE, role="staff", key=key, status=409)
    assert failed["error"]["code"] == "AUDIT_REFUSED"
    assert h.committed("staff", key) is None
    assert h.get("staff", PATH) == original


def test_organisation_receipt_rechecks_grant(h):
    grant_branding_editor(h)
    key, org = str(uuid4()), h.seed["organisation_id"]
    save(h, "organisation", org, ZONE, key=key)
    assert h.committed("admin", key)["setting"]["value"] == ZONE
    with transaction(h.app.state.engine, write=True) as db:
        db.scalars(select(m.RoleBinding).filter_by(
            department_id=h.seed["department_id"], identity_id=h.seed["identities"]["admin"],
            role=s.INSTALLATION_ADMIN_ROLE)).one().revoked = True
    h.get("admin", "/api/commands/" + key, status=403)
    save(h, "organisation", org, ZONE, key=key, status=403)


def test_active_ancestor_denies_even_masked_writes_until_local_midnight(h, monkeypatch):
    org, dept = h.seed["organisation_id"], h.seed["department_id"]
    person = h.seed["identities"]["staff"]
    monkeypatch.setattr(hierarchy, "now", lambda: datetime(2026, 1, 2, 12, 59, tzinfo=UTC))
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        db.get(m.Organisation, org).timezone = ZONE
        floor = _active_floor(db, org, h.seed["identities"]["admin"])
        floor.ends_on = date(2026, 1, 3)
        hierarchy.upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                         setting_key="timezone", state="locked", value=OTHER_ZONE, compliance_floor_id=floor.id)
        floor_id = floor.id
    result = h.get("staff", PATH)
    assert h.get("staff", "/api/me")["display_timezone_read_scopes"] == ["user"]
    assert result["value"] == OTHER_ZONE and result["allowed_actions"] == []
    assert result["locked_by"] == result["source"] == f"organisation:{org}"
    assert result["floor"] == dict(id=floor_id, starts_on="2026-01-01", ends_on="2026-01-03", active=True)
    for scope, ident, role in (("department", dept, "admin"), ("user", person, "staff"),
                               ("location", h.seed["locations"][0], "admin")):
        for value in (None, ZONE):
            assert save(h, scope, ident, value, role=role, status=409)["error"]["code"] == "SETTING_LOCKED"
    monkeypatch.setattr(hierarchy, "now", lambda: datetime(2026, 1, 2, 13, tzinfo=UTC))
    released = h.get("staff", PATH)
    assert released["floor"]["active"] is False and released["locked_by"] is None
    assert released["requested_state"] is None and released["allowed_actions"] == ["override", "inherit"]
    assert save(h, "user", person, ZONE, role="staff")["setting"]["value"] == ZONE


@pytest.mark.parametrize("value", [None, ZONE])
def test_undo_restores_dormant_lock_only_from_the_current_receipt(h, monkeypatch, value):
    monkeypatch.setattr(hierarchy, "now", lambda: datetime(2026, 2, 1, tzinfo=UTC))
    org, dept = h.seed["organisation_id"], h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        floor = _active_floor(db, org, h.seed["identities"]["admin"])
        floor_id = floor.id
        hierarchy.upsert(db, organisation_id=org, scope_type="department", scope_id=dept,
                         setting_key="timezone", state="locked", value=OTHER_ZONE, compliance_floor_id=floor_id)
        floor.status = "retired"
    dormant = read(h, "department")
    assert dormant["requested_state"] == "locked" and dormant["floor"]["active"] is False
    change = save(h, "department", dept, value)
    inverse = change["previous"]
    assert change["setting"]["floor"] is None
    for extra, status in ((dict(state="locked", compliance_floor_id=floor_id), 422), (dict(undo_of=m.uid()), 404),
                          (dict(scope_type="user", scope_id=h.seed["identities"]["admin"]), 404)):
        h.command("admin", "settings.override", {**inverse, **extra}, dept, 1 if "scope_type" in extra else 2, status=status)
    undone = h.command("admin", "settings.override", inverse, dept, 2)
    assert undone["setting"] == {**dormant, "revision": 3}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.OrganisationComplianceFloor, floor_id).status = "active"
    locked = read(h, role="staff")
    assert locked["floor"]["id"] == floor_id and locked["floor"]["active"]
    assert locked["locked_by"] == f"department:{dept}" and locked["value"] == OTHER_ZONE
    assert locked["allowed_actions"] == []
    save(h, "user", h.seed["identities"]["staff"], ZONE, role="staff", status=409)
    h.command("admin", "settings.override", undone["previous"], dept, 3, status=409)


def test_revoked_session_cannot_read_write_or_undo(h):
    person, dept = h.seed["identities"]["staff"], h.seed["department_id"]
    change = save(h, "user", person, ZONE, role="staff")
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalars(select(m.Session).filter_by(identity_id=person, revoked=False)).one()
        session.revoked = True
    read(h, role="staff", status=401)
    save(h, "user", person, None, 2, role="staff", status=401)
    h.command("staff", "settings.override", change["previous"], dept, 2, status=401)


def test_system_lock_denies_organisation_reset(h):
    grant_branding_editor(h)
    authorise = _login(h)
    with transaction(h.app.state.engine, write=True) as db:
        hierarchy.platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                  setting_key="timezone", state="locked", value=ZONE, updated_by=authorise(db).identity_id)
    result = read(h, "organisation")
    assert result["locked_by"] == "system:system" and result["floor"] is None
    save(h, "organisation", h.seed["organisation_id"], None, status=409)
    assert h.get("admin", "/api/me")["display_timezone"] == ZONE


def test_user_revision_is_shared_but_undo_is_bound_to_the_originating_department(tenants):
    h, _, _, sibling = tenants
    person, dept = h.seed["identities"]["admin"], h.seed["department_id"]
    change = save(h, "user", person, ZONE)
    undone = h.command("admin", "settings.override", change["previous"], dept, 2)
    client = h.client("admin")

    def sign_in(department):
        login = client.post("/auth/login", json=dict(username="admin", password=TEST_PASSWORD, department_id=department))
        assert login.status_code == 200, login.text
        client.headers["x-csrf-token"] = client.cookies["rota_csrf"]

    sign_in(sibling["id"])
    assert read(h)["revision"] == 3
    h.command("admin", "settings.override", undone["previous"], sibling["id"], 3, status=404)
    payload = dict(scope_type="user", scope_id=person, state="inherit", reason=REASON)
    h.command("admin", "settings.override", payload, sibling["id"], 1, status=409)
    assert h.command("admin", "settings.override", payload, sibling["id"], 3)["setting"]["revision"] == 4
    sign_in(dept)
    assert read(h)["revision"] == 4
    h.command("admin", "settings.override", undone["previous"], dept, 4, status=409)


def test_real_tenant_and_sibling_boundaries_including_restricted_postgres(tenants):
    h, _, other, sibling = tenants
    if h.app.state.engine.dialect.name == "postgresql":
        with transaction(h.app.state.engine) as db:
            assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
    staff = OTHER + "staff"
    user = other["identities"][staff]
    grant_branding_editor(h)
    original = h.get("staff", PATH)
    h.command(staff, "settings.override", dict(scope_type="user", scope_id=user, state="override", value=ZONE,
                                               reason=REASON), other["department_id"], 1)
    assert h.get(staff, "/api/me")["display_timezone"] == ZONE
    assert h.get("staff", PATH) == original
    for scope, ident in (("department", other["department_id"]), ("department", sibling["id"]),
                         ("location", other["location"]), ("user", user), ("organisation", other["organisation_id"])):
        foreign = read(h, scope, ident, status=404)
        unknown = read(h, scope, m.uid(), status=404)
        assert foreign["error"] == unknown["error"]
        save(h, scope, ident, OTHER_ZONE, status=404)
    assert h.get(staff, PATH)["value"] == ZONE
