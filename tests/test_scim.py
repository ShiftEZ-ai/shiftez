"""SCIM credential lifecycle and tenant boundaries, including the restricted PostgreSQL role."""
from dataclasses import replace
from datetime import date
from uuid import UUID

from fastapi.testclient import TestClient
from pydantic import ValidationError
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from starlette.datastructures import Headers, QueryParams

from apps.api import models as m
from apps.api.auth import digest
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from apps.api.services import scim
from apps.api.services.access import SWAP_AUTOMATION_ISSUER
from packages.contracts import schemas as s
from .api_security_support import assert_scim_refused
from .conftest import grant_branding_editor
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


ADMIN = "/api/organisation/scim-credential"
USERS = "/scim/v2/Users"
ISSUE = {"action": "issue"}
START = date(2020, 1, 1)


@pytest.mark.parametrize("body", [
    {"action": "issue", "credential_id": "00000000-0000-4000-8000-000000000001"},
    {"action": "rotate"}, {"action": "revoke"}, {"action": "rotate", "credential_id": "other"},
    {"action": "issue", "scope": "write"}, {"action": "issue", "organisation_id": "other"},
])
def test_credential_input_is_closed(body):
    with pytest.raises(ValidationError):
        s.ScimCredentialChange.model_validate(body)


def test_credential_projection_excludes_its_digest():
    identifier = m.uid()
    credential = m.ScimCredential(id=identifier, organisation_id=m.uid(), token_hash=digest("synthetic"))
    assert record(credential)["id"] == identifier and "token_hash" not in record(credential)


def test_bearer_is_one_unambiguous_credential():
    token = "scim_" + "a" * 32 + "." + "b" * 43
    header = ("bearer " + token).encode()
    assert scim._bearer(Headers({"Authorization": header.decode()})) == (str(UUID(hex="a" * 32)), digest(token))
    assert scim._bearer(Headers(raw=[(b"authorization", header)] * 2)) is None
    for bad in ("", "Basic " + token, "Bearer " + token[:-1], "Bearer " + token + ", extra"):
        assert scim._bearer(Headers({"authorization": bad})) is None


def test_only_bounded_pages_and_strict_equality_filters_are_supported():
    assert scim._page(QueryParams("startIndex=0&count=10000")) == (1, 100)
    assert scim._page(QueryParams("startIndex=-4&count=-1")) == (1, 0)
    for bad in ("count=1&count=2", "filter=a&filter=b", "startIndex=1.5", "startIndex=2147483648", "count=" + "9" * 100, "sortBy=id"):
        with pytest.raises(ValueError):
            scim._page(QueryParams(bad))
    assert scim._filter('UsErNaMe EQ "Alpha"').right.value == "alpha"
    for bad in ('', 'userName eq null', 'id pr', 'userName eq "a" or id eq "b"', r'id eq "\u0000"',
                r'userName eq "\ud800"', 'id eq "' + "a" * 512 + '"'):
        with pytest.raises(ValueError):
            scim._filter(bad)


def issue(admin):
    response = admin.post(ADMIN, json=ISSUE)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    credential = response.json()
    assert admin.get(ADMIN).json() == {"credential_id": credential["credential_id"]}
    return credential


def bearer(credential):
    return {"Authorization": "Bearer " + credential["token"]}


def grant_admins(db, h, other):
    for role, seed in (("admin", h.seed), (OTHER + "admin", other)):
        db.add(m.RoleBinding(identity_id=h.seed["identities"][role], department_id=seed["department_id"],
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=START))


def test_credential_lifecycle_is_scoped_and_never_reveals_a_stored_secret(tenants, caplog):
    h, owner, other, _ = tenants
    admin, neighbour = h.client("admin"), h.client(OTHER + "admin")
    for client in (admin, h.client("operator"), h.client("staff")):
        assert client.get(ADMIN).status_code == client.post(ADMIN, json=ISSUE).status_code == 403
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["admin"], role=s.INSTALLATION_ADMIN_ROLE,
                             department_id=other["department_id"], starts_on=START))
    assert admin.post(ADMIN, json=ISSUE).status_code == 403
    with transaction(owner, write=True) as db:
        grant_admins(db, h, other)
    assert admin.get(ADMIN).json() == {"credential_id": None}
    assert admin.post(ADMIN, json=ISSUE, headers={"x-csrf-token": ""}).status_code == 403
    assert admin.post(ADMIN, json={**ISSUE, "organisation_id": other["organisation_id"]}).status_code == 422
    first, foreign = issue(admin), issue(neighbour)
    assert admin.post(ADMIN, json=ISSUE).status_code == 409
    assert_scim_refused(admin.get(USERS))  # A valid administrator cookie conveys no SCIM authority.
    assert admin.post(ADMIN, json={"action": "revoke", "credential_id": foreign["credential_id"]}).status_code == 409
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, h.seed["organisation_id"])
        assert db.get(m.ScimCredential, first["credential_id"]).token_hash == digest(first["token"])
    rotate = {"action": "rotate", "credential_id": first["credential_id"]}
    response = admin.post(ADMIN, json=rotate)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    second = response.json()
    assert second["credential_id"] != first["credential_id"] and second["token"] != first["token"]
    assert admin.post(ADMIN, json=rotate).status_code == 409
    client = TestClient(h.app, base_url=h.settings.public_origin)
    assert_scim_refused(client.get(USERS, headers=bearer(first)))
    assert client.get(USERS, headers=bearer(second)).status_code == 200
    assert client.get(ADMIN, headers=bearer(second)).status_code == 401
    assert client.get("/api/me", headers=bearer(second)).status_code == 401
    revoked = admin.post(ADMIN, json={"action": "revoke", "credential_id": second["credential_id"]})
    assert revoked.json() == {"credential_id": None, "token": None}
    assert_scim_refused(client.get(USERS, headers=bearer(second)))
    assert client.get(USERS, headers=bearer(foreign)).status_code == 200
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, h.seed["organisation_id"])
        for credential in (first, second):
            assert db.get(m.ScimCredential, credential["credential_id"]).token_hash is None
        events = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.organisation_id == h.seed["organisation_id"], m.AuditEvent.action.like("scim_credential.%"))).all()
        assert {event.action: event.target_id for event in events} == {
            "scim_credential.create": first["credential_id"], "scim_credential.rotate": second["credential_id"],
            "scim_credential.revoke": second["credential_id"]}
        assert len(events) == 3 and all(event.schema_version == 1 and event.request_id and event.trace_id
            and event.actor_id == h.seed["identities"]["admin"] for event in events)
        evidence = repr([vars(event) for event in events]) + caplog.text
        for credential in (first, second):
            assert credential["token"] not in evidence and digest(credential["token"]) not in evidence


def test_rotation_rolls_back_when_the_audit_cannot_be_recorded(h, monkeypatch):
    admin = grant_branding_editor(h).client("admin")
    original = issue(admin)

    def unavailable(*args, **kwargs):
        raise Problem(503, "AUDIT_UNAVAILABLE", "Synthetic audit refusal")

    monkeypatch.setattr(scim, "record_event", unavailable)
    rejected = admin.post(ADMIN, json={"action": "rotate", "credential_id": original["credential_id"]})
    assert rejected.status_code == 503 and rejected.json()["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert admin.get(ADMIN).json() == {"credential_id": original["credential_id"]}
    assert admin.get(USERS, headers=bearer(original)).status_code == 200


def seed_directory(db, h, other):
    grant_admins(db, h, other)
    ids = {}
    for name in ("active", "pending", "disabled", "elsewhere", "shared", "unbound", "automation"):
        identity = m.Identity(issuer=SWAP_AUTOMATION_ISSUER if name == "automation" else "synthetic",
                              subject="private-" + name, display_name="Synthetic " + name, disabled=name == "disabled")
        db.add(identity)
        db.flush()
        account = m.Account(identity_id=identity.id, username=name, email=name + "@example.test",
                            accepted_at=None if name == "pending" else m.now())
        db.add(account)
        if name != "unbound":
            department = (other if name == "elsewhere" else h.seed)["department_id"]
            db.add(m.RoleBinding(identity_id=identity.id, role="staff", department_id=department, starts_on=START))
        if name == "shared":
            db.add(m.RoleBinding(identity_id=identity.id, role="staff", department_id=other["department_id"],
                                 starts_on=START, revoked=True))
        db.flush()
        ids[name] = account.id
    return ids


def test_users_count_pages_filters_and_resource_reads_share_one_tenant_boundary(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        ids = seed_directory(db, h, other)
    ours, theirs = issue(h.client("admin")), issue(h.client(OTHER + "admin"))
    client = TestClient(h.app, base_url=h.settings.public_origin, headers=bearer(ours))
    foreign = client.get(USERS, headers=bearer(theirs)).json()
    assert foreign["totalResults"] == 1 and foreign["Resources"][0]["id"] == ids["elsewhere"]
    assert h.client("admin").get(USERS, headers=bearer(theirs)).json() == foreign
    reply = client.get(USERS)
    assert reply.status_code == 200 and reply.headers["content-type"] == "application/scim+json"
    assert reply.headers["cache-control"] == "no-store" and not reply.cookies
    data = reply.json()
    assert data["totalResults"] == data["itemsPerPage"] == 3 and data["startIndex"] == 1
    assert data["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:ListResponse"]
    assert {row["userName"]: row["active"] for row in data["Resources"]} == {
        "active": True, "pending": False, "disabled": False}
    assert [row["id"] for row in data["Resources"]] == sorted(ids[n] for n in ("active", "pending", "disabled"))
    for index, row in enumerate(data["Resources"], start=1):
        page = client.get(USERS, params={"startIndex": index, "count": 1}).json()
        assert page == {**data, "startIndex": index, "itemsPerPage": 1, "Resources": [row]}
        assert client.get(USERS + "/" + row["id"]).json() == row
        assert row == {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "id": ids[row["userName"]],
                       "userName": row["userName"], "active": row["active"], "displayName": "Synthetic " + row["userName"],
                       "meta": {"resourceType": "User", "location": h.settings.public_origin + USERS + "/" + row["id"]}}
    for params in ({"count": 0}, {"startIndex": 5}):
        empty = client.get(USERS, params=params).json()
        assert empty["totalResults"] == 3 and empty["itemsPerPage"] == 0 and empty["Resources"] == []
    for expression in ('userName eq "ACTIVE"', f'id eq "{ids["active"]}"'):
        found = client.get(USERS, params={"filter": expression}).json()
        assert found["totalResults"] == 1 and found["Resources"][0]["id"] == ids["active"]
    missing = client.get(USERS + "/" + m.uid())
    assert missing.status_code == 404
    for name in ("elsewhere", "shared", "unbound", "automation"):
        denied = client.get(USERS + "/" + ids[name])
        assert denied.status_code == 404 and denied.json() == missing.json()
        for expression in (f'userName eq "{name}"', f'id eq "{ids[name]}"'):
            empty = client.get(USERS, params={"filter": expression}).json()
            assert empty["totalResults"] == 0 and empty["Resources"] == []
    invalid = client.get(USERS, params={"filter": 'emails eq "private@example.test"'})
    assert invalid.status_code == 400 and invalid.json()["scimType"] == "invalidFilter"
    assert "private" not in invalid.text
    assert client.get(USERS, params={"count": "1.2"}).status_code == 400
    forged = ours["token"].replace(UUID(h.seed["organisation_id"]).hex, UUID(other["organisation_id"]).hex)
    for path in (USERS, USERS + "/" + ids["elsewhere"]):
        assert_scim_refused(client.get(path, headers={"Authorization": "Bearer " + forged}))
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, h.seed["organisation_id"])
        event = db.scalar(select(m.ScimEvent).where(m.ScimEvent.correlation_id == reply.headers["x-correlation-id"]))
        assert (event.action, event.credential_id, event.result_count) == ("list", ours["credential_id"], 3)
        events = db.scalars(select(m.ScimEvent).where(m.ScimEvent.credential_id == ours["credential_id"])).all()
        assert {e.target_id for e in events if e.target_id} == {row["id"] for row in data["Resources"]}
        assert all(ours["token"] not in repr(vars(e)) and "@example.test" not in repr(vars(e)) for e in events)
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, h.seed["organisation_id"]).paused_at = m.now()
    assert_scim_refused(client.get(USERS))
    assert client.get(USERS, headers=bearer(theirs)).status_code == 200


def test_scim_budget_is_independent_per_credential(tenants, monkeypatch):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        grant_admins(db, h, other)
    ours, theirs = issue(h.client("admin")), issue(h.client(OTHER + "admin"))
    monkeypatch.setattr(h.app.state, "settings", replace(h.settings, rate_exports_per_minute=1))
    client = TestClient(h.app, base_url=h.settings.public_origin)
    assert client.get(USERS, headers=bearer(ours)).status_code == 200
    limited = client.get(USERS, headers=bearer(ours))
    assert limited.status_code == 429 and int(limited.headers["Retry-After"]) > 0
    assert client.get(USERS, headers=bearer(theirs)).status_code == 200


@pytest.mark.postgres
def test_postgres_scim_is_fail_closed_and_read_history_is_append_only(runtime, pg):
    admin = grant_branding_editor(runtime).client("admin")
    credential = issue(admin)
    assert admin.get(USERS, headers=bearer(credential)).status_code == 200
    engine = runtime.app.state.engine
    with transaction(pg.app.state.engine, write=True) as db:
        for table in ("scim_credentials", "scim_events"):
            assert db.scalar(text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
                                  "WHERE oid = CAST(:table AS regclass)"), {"table": table})
        other = m.Organisation(name="Synthetic separate tenant", timezone="UTC")
        db.add(other)
        db.flush()
        foreign = other.id
    for scope in (None, foreign, runtime.seed["organisation_id"]):
        with transaction(engine) as db:
            if scope:
                bind_organisation(db, scope)
            for model in (m.ScimCredential, m.ScimEvent):
                assert len(db.scalars(select(model)).all()) == int(scope == runtime.seed["organisation_id"])
                assert not db.scalar(text("SELECT has_table_privilege(:role, :table, 'SELECT')"),
                                     {"role": runtime.worker_role, "table": model.__tablename__})
    with pytest.raises(IntegrityError) as duplicate, transaction(engine, write=True) as db:
        bind_organisation(db, runtime.seed["organisation_id"])
        db.add(m.ScimCredential(organisation_id=runtime.seed["organisation_id"], token_hash=digest("synthetic")))
        db.flush()
    assert duplicate.value.orig.sqlstate == "23505"
    with pytest.raises(IntegrityError) as mismatch, transaction(engine, write=True) as db:
        bind_organisation(db, foreign)
        db.add(m.ScimEvent(organisation_id=foreign, credential_id=credential["credential_id"],
                           action="list", correlation_id="synthetic"))
        db.flush()
    assert mismatch.value.orig.sqlstate == "23503"
    with pytest.raises(DBAPIError) as denied, transaction(engine, write=True) as db:
        bind_organisation(db, foreign)
        db.add(m.ScimCredential(organisation_id=runtime.seed["organisation_id"], token_hash=digest("synthetic")))
        db.flush()
    assert denied.value.orig.sqlstate == "42501"
    with pytest.raises(DBAPIError) as denied, transaction(engine, write=True) as db:
        bind_organisation(db, runtime.seed["organisation_id"])
        db.execute(text("UPDATE scim_events SET result_count=0"))
    assert denied.value.orig.sqlstate == "42501"
