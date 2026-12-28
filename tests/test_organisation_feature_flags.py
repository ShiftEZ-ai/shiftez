"""Per-organisation feature flags: off by default, scoped to one organisation, audited, and never over a safety rule."""
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services.feature_flags import is_feature_enabled
from packages.contracts import schemas as s
from packages.domain.conditions import effective_severity
from packages.domain.validation import evaluate
from .conftest import grant_branding_editor
from .governance_support import identity
from .test_mandatory_safety_rules import CASES, assert_hard_safety, rule_for, safety_workspace
from .test_organisation_isolation import OTHER, tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)
from .unit_seed import SqliteScenarioPool

pytestmark = pytest.mark.invariant(guards=(
    "tests/conftest.py", "requirements/", "pyproject.toml", "migrations/", "apps/api/db.py", "apps/api/models.py",
    "apps/api/auth.py", "apps/api/main.py", "apps/api/services/access.py", "apps/api/services/feature_flags.py",
    "packages/contracts/", "packages/domain/conditions.py", "tests/test_mandatory_safety_rules.py",
    "tests/test_organisation_isolation.py", "tests/test_postgres_roles.py",
))

PATH = "/api/organisation/feature-flags"
FLAG = "pilot_planner"
TARGETS = sorted(s.ALWAYS_MANDATORY_KINDS)


def _preauth_roles(harness):
    for role in ('admin', 'coordinator', 'staff', 'auditor', 'operator'):
        harness.client(role)


@pytest.fixture(scope='module')
def _feature_flag_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp('organisation-feature-flags'),
        template_path,
        seed,
        base_setup=_preauth_roles,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        yield request.getfixturevalue('pg')
        return
    yield request.getfixturevalue('_feature_flag_sqlite_pool').prepare_test()


@pytest.fixture
def organisation_admin(h):
    """The seeded admin also holds the installation grant that organisation-wide settings require."""
    return grant_branding_editor(h)


def put(h, role, enabled, key=FLAG, status=200, **body):
    response = h.client(role).put(f"{PATH}/{key}", json={"enabled": enabled, **body})
    assert response.status_code == status, response.text
    return response.json()


def flags(h, role="admin"):
    return {row["flag_key"]: row["enabled"] for row in h.get(role, PATH)["flags"]}


def evaluated(engine, organisation_id, key=FLAG, bound=None):
    with transaction(engine) as db:
        bind_organisation(db, bound or organisation_id)
        return is_feature_enabled(db, organisation_id, key)


def toggles(engine):
    with transaction(engine) as db:
        return [(row.actor_id, row.department_id, row.target_id, row.reason, row.detail) for row in db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "feature_flag.update")
            .order_by(m.AuditEvent.created_at, m.AuditEvent.id))]


def test_flag_is_off_until_enabled_and_a_switch_off_applies_to_an_open_reader(organisation_admin):
    h = organisation_admin
    engine, organisation = h.app.state.engine, h.seed["organisation_id"]
    assert flags(h) == {} and not evaluated(engine, organisation)
    saved = put(h, "admin", True, note="First pilot group")
    assert saved["enabled"] is True and saved["note"] == "First pilot group"
    assert saved["updated_by"] == h.seed["identities"]["admin"] and saved["updated_at"] == saved["created_at"]
    assert flags(h) == {FLAG: True} and evaluated(engine, organisation)
    assert not evaluated(engine, organisation, "another_feature")
    with transaction(engine) as db:
        bind_organisation(db, organisation)
        assert db.scalar(select(m.OrganisationFeatureFlag)).enabled  # the session now holds the enabled row
        assert is_feature_enabled(db, organisation, FLAG)
        db.rollback()
        off = put(h, "admin", False)
        assert not is_feature_enabled(db, organisation, FLAG)  # same session and process: nothing is cached
    assert off["id"] == saved["id"] and off["note"] is None  # each save replaces the note
    assert flags(h) == {FLAG: False}


def test_evaluation_fails_closed_without_the_matching_organisation_or_a_valid_key(organisation_admin):
    h = organisation_admin
    engine, organisation = h.app.state.engine, h.seed["organisation_id"]
    put(h, "admin", True)
    with transaction(engine) as db:
        assert not is_feature_enabled(db, organisation, FLAG)  # no organisation bound
        bind_organisation(db, organisation)
        assert is_feature_enabled(db, organisation, FLAG)
        for scope in (None, "", "00000000-0000-0000-0000-000000000000"):
            assert not is_feature_enabled(db, scope, FLAG)
        for key in (None, "", FLAG.upper(), FLAG + "\n", FLAG + " ", 7):
            assert not is_feature_enabled(db, organisation, key)


def test_one_organisations_flag_never_reaches_another(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    here, there = h.seed["organisation_id"], other["organisation_id"]
    F = m.OrganisationFeatureFlag
    with transaction(owner, write=True) as db:
        for admin, department in ((h.seed["identities"]["admin"], h.seed["department_id"]),
                                  (other["identities"][OTHER + "admin"], other["department_id"])):
            db.add(m.RoleBinding(identity_id=admin, department_id=department, role=s.INSTALLATION_ADMIN_ROLE,
                                 starts_on=date(2020, 1, 1)))
    engine = h.app.state.engine
    mine = put(h, "admin", True, note="First organisation only")
    assert flags(h) == {FLAG: True} and flags(h, OTHER + "admin") == {}
    assert evaluated(engine, here) and not evaluated(engine, there)
    assert not evaluated(engine, here, bound=there)  # naming another organisation than the bound one reads as off
    # The same key in the other organisation is a separate row, and its changes stay there.
    theirs = put(h, OTHER + "admin", False)
    assert theirs["id"] != mine["id"] and flags(h) == {FLAG: True}
    assert mine["id"] not in h.client(OTHER + "admin").get(PATH).text
    put(h, "admin", False), put(h, OTHER + "admin", True)
    assert not evaluated(engine, here) and evaluated(engine, there)
    assert {(actor, department, detail["organisation_id"]) for actor, department, _, _, detail in toggles(owner)} == {
        (h.seed["identities"]["admin"], h.seed["department_id"], here),
        (other["identities"][OTHER + "admin"], other["department_id"], there)}
    with transaction(owner, write=True) as db:
        bind_organisation(db, here)
        with pytest.raises(IntegrityError), db.begin_nested():
            db.add(F(organisation_id=here, flag_key=FLAG))
            db.flush()
    if owner.dialect.name != "postgresql":
        return
    # The production-shaped role owns no table, so row security applies whatever the query asks for.
    insert = text("INSERT INTO organisation_feature_flags (id, revision, created_at, updated_at, organisation_id, flag_key)"
                  " VALUES ('synthetic', 1, now(), now(), :org, 'smuggled')")
    for bound, visible in ((None, set()), (here, {mine["id"]}), (there, {theirs["id"]})):
        with transaction(engine) as db:
            if bound:
                bind_organisation(db, bound)
            assert set(db.scalars(text("SELECT id FROM organisation_feature_flags"))) == visible
            assert db.execute(text("UPDATE organisation_feature_flags SET enabled = true")).rowcount == len(visible)
            assert db.execute(text("DELETE FROM organisation_feature_flags")).rowcount == len(visible)
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.execute(insert, {"org": here if bound == there else there})
            assert error.value.orig.sqlstate == "42501"
            db.rollback()


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_only_an_organisation_administrator_may_change_a_flag(h, role):
    if role not in h.seed["identities"] and role != s.INSTALLATION_ADMIN_ROLE:
        identity(h, role, [role])
    assert h.client(role).get(PATH).status_code == (200 if role in {"admin", s.INSTALLATION_ADMIN_ROLE} else 403)
    # A department's admin alone cannot switch a feature for every department, as for other organisation settings.
    refused = put(h, role, True, status=403)
    assert refused["error"]["code"] == ("FORBIDDEN" if role == s.BILLING_ROLE else "ORGANISATION_ADMIN_REQUIRED")
    assert flags(h) == {} and toggles(h.app.state.engine) == []


def test_another_organisations_installation_grant_gives_no_authority_here(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["admin"], department_id=other["department_id"],
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    put(h, "admin", True, status=403)
    assert flags(h) == {} and toggles(owner) == []


@pytest.mark.parametrize("role", ["staff", "coordinator", "auditor"])
def test_an_installation_grant_reads_flags_only_in_its_own_organisation(tenants, role):  # noqa: F811
    h, owner, other, sibling = tenants

    def grant(department_id):
        with transaction(owner, write=True) as db:
            db.add(m.RoleBinding(identity_id=h.seed["identities"][role], department_id=department_id,
                                 role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))

    with transaction(owner, write=True) as db:
        bind_organisation(db, h.seed["organisation_id"])
        db.add(m.OrganisationFeatureFlag(organisation_id=h.seed["organisation_id"], flag_key=FLAG, enabled=True,
                                         note="Private pilot note"))
    h.client(role)  # sign in to the first organisation before a second department would ask for a choice
    grant(other["department_id"])
    me = h.get(role, "/api/me")
    assert s.INSTALLATION_ADMIN_ROLE not in me["roles"]  # the other organisation's grant counts there only
    assert "feature_flags.read" not in me["permissions"]
    refused = h.client(role).get(PATH)
    assert refused.status_code == 403 and FLAG not in refused.text and "Private pilot note" not in refused.text
    put(h, role, False, status=403)
    assert flags(h) == {FLAG: True} and toggles(owner) == []
    grant(sibling["id"])  # a grant in another department of this organisation may read, but still not change
    assert flags(h, role) == {FLAG: True}
    put(h, role, False, status=403)
    assert flags(h) == {FLAG: True} and toggles(owner) == []


def test_flags_require_a_session_csrf_and_the_same_origin(organisation_admin):
    h = organisation_admin
    with TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin}) as client:
        assert client.get(PATH).status_code == 401
        assert client.put(f"{PATH}/{FLAG}", json={"enabled": True}).status_code == 401
    client = h.client("admin")
    for headers in ({"x-csrf-token": ""}, {"origin": "https://untrusted.example"}):
        assert client.put(f"{PATH}/{FLAG}", json={"enabled": True}, headers=headers).status_code == 403
    assert flags(h) == {}


def test_every_change_is_audited_with_its_before_and_after_state(organisation_admin):
    h = organisation_admin
    ident = put(h, "admin", True, note="First pilot group")["id"]
    put(h, "admin", False, note="Fault seen in the pilot")
    put(h, "admin", False)
    actor, department, organisation = (h.seed["identities"]["admin"], h.seed["department_id"], h.seed["organisation_id"])
    scope = {"organisation_id": organisation, "flag_key": FLAG, "target_label": FLAG}
    pilot, fault = "First pilot group", "Fault seen in the pilot"
    def changed(**fields):
        return [{"field": key, "before": before, "after": after} for key, (before, after) in fields.items()]
    assert toggles(h.app.state.engine) == [
        (actor, department, ident, pilot,
         {**scope, "previous_enabled": False, "enabled": True, "previous_note": None, "note": pilot,
          "changes": changed(enabled=(False, True), note=(None, pilot))}),
        (actor, department, ident, fault,
         {**scope, "previous_enabled": True, "enabled": False, "previous_note": pilot, "note": fault,
          "changes": changed(enabled=(True, False), note=(pilot, fault))}),
        (actor, department, ident, f"Turned off {FLAG}",
         {**scope, "previous_enabled": False, "enabled": False, "previous_note": fault, "note": None,
          "changes": changed(note=(fault, None))})]
    shown = [event for event in h.get("auditor", "/api/audit")["events"] if event["action"] == "feature_flag.update"]
    assert len(shown) == 3 and all(event["target_label"] == FLAG for event in shown)


@pytest.mark.parametrize("body", [{}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": None}, {"enabled": True, "note": ""},
                                  {"enabled": True, "note": "x" * (s.FEATURE_FLAG_LIMITS["note"] + 1)},
                                  {"enabled": True, "organisation_id": "00000000-0000-0000-0000-000000000000"}])
def test_malformed_changes_are_refused(organisation_admin, body):
    h = organisation_admin
    assert h.client("admin").put(f"{PATH}/{FLAG}", json=body).status_code == 422
    assert flags(h) == {} and toggles(h.app.state.engine) == []


@pytest.mark.parametrize("key", ["a", FLAG, "planner2", "x" * s.FEATURE_FLAG_LIMITS["key"], "minimum_wage", "rest_view"])
def test_canonical_keys_are_accepted(key):
    assert TypeAdapter(s.FeatureFlagKey).validate_python(key) == key == s.check_feature_flag_key(key)


@pytest.mark.parametrize("key", [
    "", "2nd", "_x", "x_", "a__b", "a-b", "a.b", "A", "a b", "é", "a\n", "x" * (s.FEATURE_FLAG_LIMITS["key"] + 1),
    "safety", "safety_checks", "disable_safety", "mandatory_rules",
    *TARGETS, *(f"disable_{kind}" for kind in TARGETS), *(f"{kind}_off" for kind in TARGETS)])
def test_other_spellings_and_safety_rules_are_refused_by_schema_and_service(key):
    with pytest.raises(ValidationError):
        TypeAdapter(s.FeatureFlagKey).validate_python(key)
    with pytest.raises(ValueError):
        s.check_feature_flag_key(key)


def test_no_request_or_stored_row_can_switch_a_safety_rule(organisation_admin):
    h = organisation_admin
    engine, organisation = h.app.state.engine, h.seed["organisation_id"]
    for kind in TARGETS:
        assert put(h, "admin", False, kind, status=422)["error"]["code"] == "SCHEMA_INVALID"
    assert flags(h) == {} and toggles(engine) == []
    with transaction(engine, write=True) as db:  # rows written around the API still evaluate as off
        db.add_all(m.OrganisationFeatureFlag(organisation_id=organisation, flag_key=kind, enabled=True) for kind in TARGETS)
    assert not any(evaluated(engine, organisation, kind) for kind in TARGETS)


@pytest.mark.parametrize("kind,entry,slot,code", CASES, ids=[case[0] for case in CASES])
def test_safety_rules_stay_hard_whatever_the_flags_say(organisation_admin, monkeypatch, kind, entry, slot, code):
    h = organisation_admin
    workspace = safety_workspace(h, monkeypatch, kind)
    policy = h.stored_advisory_safety(rule_for(h, kind))["id"]
    before = h.snapshot(workspace)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.OrganisationFeatureFlag(organisation_id=h.seed["organisation_id"], flag_key=key, enabled=state)
                   for key, state in ((kind, False), (f"disable_{kind}", True)))
    for enabled in (True, False):
        put(h, "admin", enabled)
        data = h.snapshot(workspace)
        assert data["fingerprint"] == before["fingerprint"]
        assert evaluate(data)["findings"] == evaluate(before)["findings"]
    assert_hard_safety(h, workspace, data, policy, code)


def test_scheduling_code_cannot_read_feature_flags():
    assert all(effective_severity(kind, "advisory") == "mandatory" for kind in s.ALWAYS_MANDATORY_KINDS)
    root = Path(__file__).resolve().parents[1]
    readers = [path for folder in ("packages/domain", "apps/worker") for path in (root / folder).rglob("*.py")
               if any(name in path.read_text(encoding="utf-8") for name in ("feature_flag", "FeatureFlag", "is_feature_enabled"))]
    assert readers == []
