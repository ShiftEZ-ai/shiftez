"""Account lifecycle evidence belongs to the affected sign-in, even before it has a session."""
from dataclasses import replace
import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import select

from apps.api import models as m, oidc
from apps.api.auth import digest
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import accounts, audit_log
from .test_accounts import PASSWORD, acc, anonymous, invite, sign_in, token_of, users_file  # noqa: F401 (fixture)
from .test_audit_siem_dev_portal import _seed_agent_call
from .test_platform_organisations import harbour, owner_engine, platform, runtime  # noqa: F401 (fixtures)


PRIVATE = ("ip_address", "user_agent", "request_id", "trace_id", "support_grant_id", "impersonator_id")
TRACE = "a123456789abcdef" * 2


def check_private_transport(row, forbidden):
    assert row.ip_address is row.user_agent is None
    stored = [getattr(row, column.key) for column in m.AuditEvent.__table__.columns]
    assert all(value not in str(stored) for value in forbidden)


def check_event(row, identity, department, organisation, correlation, reason, detail, forbidden=()):
    assert (row.actor_id, row.target_id, row.target_type) == (identity, identity, "identity")
    assert (row.department_id, row.organisation_id) == (department, organisation)
    assert (row.outcome, row.schema_version) == ("success", 1)
    assert row.request_id == row.trace_id == row.correlation_id == correlation
    assert row.reason == reason and row.detail == detail
    assert row.support_grant_id is row.impersonator_id is None
    assert row.before_summary is row.after_summary is None
    check_private_transport(row, forbidden)


def check_readers(h, identity, ids, secrets):
    query = f"?actor_id={identity}&target_id={identity}"
    auditor = h.client("auditor")
    page = auditor.get("/api/audit" + query)
    stream = auditor.get("/api/audit.jsonl" + query)
    csv = auditor.get("/api/audit.csv" + query)
    assert {row["id"] for row in page.json()["events"]} == ids
    assert {json.loads(line)["id"] for line in stream.text.splitlines()} == ids
    for response in [page, stream, csv, *(auditor.get(f"/api/audit/{key}") for key in ids)]:
        assert response.status_code == 200
        assert all(value not in response.text for value in (*PRIVATE, *secrets))
    for row in page.json()["events"]:
        assert row["correlation_id"] in csv.text
        h.get("operator", "/api/audit/" + row["id"], status=404)
    assert h.get("operator", "/api/audit" + query)["events"] == []


def test_account_password_events_keep_only_server_correlation_and_safe_references(acc, monkeypatch):
    username = "canary.signin"
    invited = invite(acc, username)
    identity = invited["record"]["id"]
    # Exercise the default recorder inside revocation even when a companion still writes legacy rows.
    end_sessions = accounts.end_sessions
    actor = SimpleNamespace(identity_id=identity, department_id=acc.seed["department_id"])
    probes = []

    def observe_revocation(db, *args, **kwargs):
        count = end_sessions(db, *args, **kwargs)
        probe = audit_log.record_event(db, actor, "agent_grant.revoke", reason="Synthetic revocation")
        db.expunge(probe)
        probes.append(probe)
        return count

    monkeypatch.setattr(accounts, "end_sessions", observe_revocation)
    token = token_of(invited)
    public = anonymous(acc)
    headers = {"user-agent": f"browser-canary /invite/{token}", "x-trace-id": token,
               "x-request-id": token, "x-correlation-id": token, "x-support-grant-id": token}
    accepted = public.post(f"/api/account-links/{token}", json={"password": PASSWORD}, headers=headers)
    assert accepted.status_code == 200
    client, status = sign_in(acc, username, PASSWORD)
    assert status == 200
    changed_password = "fresh synthetic passphrase 78"
    changed = client.post("/api/account/password", headers={**headers, "traceparent": f"00-{TRACE}-123456789abcdef0-01"},
                          json={"current_password": PASSWORD, "new_password": changed_password})
    assert changed.json() == {"changed": True, "sessions_ended": 0}
    link = acc.command("admin", "account.reset_link", {"reason": "Synthetic recovery"}, identity)
    recovery = token_of(link)
    path = f"/api/account-links/{recovery}"
    grant_id, _ = _seed_agent_call(acc.app.state.engine, organisation_id=acc.seed["organisation_id"],
                                   department_id=acc.seed["department_id"], identity_id=identity,
                                   person_id=acc.seed["people"][0])
    saved = acc.users.read_text(encoding="utf-8")
    acc.users.write_text('{"users": {}}', encoding="utf-8")
    failed = public.post(path, json={"password": PASSWORD}, headers=headers)
    assert failed.status_code == 503 and client.get("/api/me").status_code == 200
    acc.users.write_text(saved, encoding="utf-8")
    reset = public.post(path, json={"password": PASSWORD}, headers={**headers, "x-trace-id": digest(recovery)})
    assert reset.status_code == 200 and client.get("/api/me").status_code == 401

    forbidden = (username, PASSWORD, changed_password, "browser-canary", TRACE, token, digest(token), recovery,
                 digest(recovery), users_file(acc)[username]["password"], "/api/account-links/")
    assert [row.request_id for row in probes] == [
        response.headers["x-correlation-id"] for response in (accepted, changed, failed, reset)]
    for probe in probes:
        assert probe.trace_id == probe.request_id
        check_private_transport(probe, forbidden)
    forbidden += (failed.headers["x-correlation-id"],)
    with transaction(acc.app.state.engine) as db:
        links = dict(db.execute(select(m.AccountLink.purpose, m.AccountLink.id).where(
            m.AccountLink.identity_id == identity)).all())
        rows = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == identity,
                                                     m.AuditEvent.action.like("account.%"))).all()
        assert sorted(row.action for row in rows) == [
            "account.invite", "account.invite_accepted", "account.password_change",
            "account.password_reset", "account.reset_link"]
        revoked = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action.in_(["auth.session_revoke", "agent_grant.revoke"]), m.AuditEvent.actor_id == identity)).all()
        assert sorted(row.action for row in revoked) == ["agent_grant.revoke", "auth.session_revoke"]
        assert next(row.target_id for row in revoked if row.action == "agent_grant.revoke") == grant_id
        for row in revoked:
            assert row.correlation_id == reset.headers["x-correlation-id"]
            assert row.request_id == row.trace_id == (row.correlation_id if row.schema_version else None)
            check_private_transport(row, forbidden)
        expected = {
            "account.invite_accepted": (accepted, "Invitation accepted; password set",
                                        {"link_id": links["invite"], "sessions_ended": 0}),
            "account.password_change": (changed, "Changed own password", {"sessions_ended": 0}),
            "account.password_reset": (reset, "Password reset with a one-time link",
                                       {"link_id": links["reset"], "sessions_ended": 1}),
        }
        ids = set()
        for row in rows:
            if row.action in expected:
                response, reason, detail = expected[row.action]
                check_event(row, identity, acc.seed["department_id"], acc.seed["organisation_id"],
                            response.headers["x-correlation-id"], reason, detail, (*forbidden, "New Person (test)"))
                ids.add(row.id)
    check_readers(acc, identity, ids, forbidden)


def test_refused_account_operation_restores_transport_for_unrelated_events(h):
    actor = SimpleNamespace(identity_id=h.seed["identities"]["admin"], department_id=h.seed["department_id"])
    with transaction(h.app.state.engine, write=True) as db:
        db.info.update(request_id="server-request", trace_id=TRACE, user_agent="ordinary-agent", ip_address="192.0.2.19")
        with pytest.raises(Problem) as refused:
            accounts.accept_link(db, m.uid(), PASSWORD, h.settings, "server-request", password_hash=None)
        assert refused.value.code == "LINK_INVALID"
        event = audit_log.record_event(db, actor, "feature_flag.update", reason="Synthetic change")
        assert (event.request_id, event.trace_id) == ("server-request", TRACE)
        assert (event.user_agent, event.ip_address) == ("ordinary-agent", "192.0.2.19")


@pytest.mark.parametrize("correlation", ["callback-request", None])
def test_first_sign_in_uses_the_callback_or_a_fresh_reference(acc, correlation):
    settings = replace(acc.settings, oidc_issuer="https://idp.example.test")
    invited = invite(acc, "pending.user")
    identity = invited["record"]["id"]
    path = f"/api/account-links/{token_of(invited)}"
    assert anonymous(acc).post(path, json={"password": PASSWORD}).status_code == 200
    with transaction(acc.app.state.engine, write=True) as db:
        pending = db.get(m.Identity, identity)
        pending.issuer, pending.subject = settings.oidc_issuer, "pending:pending.user"
        pending.disabled = True
    claims = {"sub": "provider-subject-canary", "preferred_username": "pending.user"}
    # Access is checked after binding and flushing. A refusal must roll both the binding and its event back.
    with pytest.raises(Problem) as refused:
        with transaction(acc.app.state.engine, write=True) as db:
            oidc.finish_flow(db, settings, claims, correlation_id="refused-callback")
    assert refused.value.code == "INVALID_LOGIN"
    with transaction(acc.app.state.engine, write=True) as db:
        pending = db.get(m.Identity, identity)
        assert pending.subject == "pending:pending.user"
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.first_sign_in")) is None
        pending.disabled = False
    with transaction(acc.app.state.engine, write=True) as db:
        db.info.update(trace_id=TRACE, user_agent="browser-canary", ip_address="192.0.2.19")
        assert oidc.finish_flow(db, settings, claims, correlation_id=correlation)["token"]
    with transaction(acc.app.state.engine, write=True) as db:
        assert oidc.finish_flow(db, settings, claims)["token"]
    forbidden = (*claims.values(), TRACE, "192.0.2.19", "browser-canary")
    with transaction(acc.app.state.engine) as db:
        row = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.first_sign_in")).one()
        if correlation is None:
            assert UUID(row.correlation_id).version == 4
        check_event(row, identity, acc.seed["department_id"], acc.seed["organisation_id"],
                    correlation or row.correlation_id, "First sign-in bound the provider's user ID", {}, forbidden)
        ids = {row.id, db.scalars(select(m.AuditEvent.id).where(m.AuditEvent.action == "account.invite_accepted")).one()}
    check_readers(acc, identity, ids, forbidden)


def test_invitation_belongs_to_the_new_organisation_not_the_issuer(harbour, owner_engine):
    h, organisation, admin = harbour
    with transaction(owner_engine) as db:
        link = db.scalars(select(m.AccountLink).where(m.AccountLink.purpose == "invite")).one()
        row = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "account.invite_accepted")).one()
        assert link.created_by != link.identity_id and link.department_id != h.seed["department_id"]
        check_event(row, link.identity_id, link.department_id, organisation, row.correlation_id,
                    "Invitation accepted; password set", {"link_id": link.id, "sessions_ended": 0})
        path = f"/api/audit/{row.id}"
    assert admin.get(path).status_code == 200
    h.get("auditor", path, status=404)
