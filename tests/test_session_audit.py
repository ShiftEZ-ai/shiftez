"""The session owns the audit subject and tenant even when someone else ends it."""
from datetime import timedelta

from sqlalchemy import delete, event, select

from apps.api import auth, models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import accounts
from .conftest import TEST_PASSWORD
from .governance_support import identity
from .test_accounts import anonymous
from .test_support_access import harbour, inside, platform, runtime  # noqa: F401 (fixtures)


def check_envelope(row, organisation, department, session_id, owner, actor, grant, correlation):
    assert (row.support_grant_id, row.impersonator_id) == (grant, owner if grant else None)
    assert (row.organisation_id, row.department_id) == (organisation, department)
    assert row.actor_id == actor and row.detail["identity_id"] == owner
    assert row.target_type == "session" and row.target_id == row.detail["session_id"] == session_id
    assert row.correlation_id == correlation and row.request_id and row.trace_id
    assert row.schema_version == 1 and row.outcome == "success"
    assert row.ip_address is None and row.user_agent is None
    assert row.before_summary is None and row.after_summary is None


def test_support_logout_records_the_approved_session_once(inside):
    h, organisation, admin, grant, client = inside
    operator = h.seed["identities"]["operator"]
    with transaction(h.app.state.engine) as db:
        session = db.scalars(select(m.Session).where(
            m.Session.token_hash == auth.digest(client.cookies["rota_session"]))).one()
        session_id, department = session.id, session.department_id
        device, network = session.device_label, session.network_label

    response = client.post("/auth/logout", headers={
        "user-agent": "Private browser marker", "x-impersonator-id": "untrusted",
        "x-support-grant-id": "untrusted", "x-trace-id": "logout-trace"})
    assert response.status_code == 200
    with transaction(h.app.state.engine) as db:
        row = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.target_id == session_id, m.AuditEvent.action == "auth.sign_out")).one()
        check_envelope(row, organisation, department, session_id, operator, operator, grant["id"],
                       response.headers["x-correlation-id"])
        assert row.request_id == row.correlation_id and row.trace_id == "logout-trace"
        assert row.reason == "Signed out"
        assert row.detail == {"person_id": None, "identity_id": operator, "session_id": session_id,
                              "device_label": device, "network_label": network}
        path = f"/api/audit/{row.id}"
    shown = admin.get(path)
    assert shown.status_code == 200 and shown.json()["target_id"] == session_id
    assert {"impersonator_id", "support_grant_id", "ip_address", "user_agent",
            "trace_id", "request_id"}.isdisjoint(shown.json())
    assert grant["id"] not in shown.text and "Private browser marker" not in shown.text
    h.get("auditor", path, status=404)


def test_revocation_preserves_ownership_and_tenant_after_pruning(inside):
    h, organisation, admin, grant, client = inside
    home, department = h.seed["organisation_id"], h.seed["department_id"]
    owner, person = h.seed["identities"]["operator"], h.seed["people"][0]
    revoker = h.client("admin")
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, organisation)
        # Approval ended, but the account still needs to revoke this credential.
        db.get(m.SupportGrant, grant["id"]).expires_at = m.now() - timedelta(minutes=1)
        session = db.scalars(select(m.Session).where(
            m.Session.token_hash == auth.digest(client.cookies["rota_session"]))).one()
        support_id, support_department = session.id, session.department_id
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, home)
        operator = db.get(m.Identity, owner)
        operator.person_id = person
        ordinary = {auth.issue_session(db, operator, department, h.settings)["session_id"] for _ in range(4)}

    with transaction(h.app.state.engine, write=True) as db:
        actor = auth.authenticate(db, revoker.cookies["rota_session"], settings=h.settings)
        reads = []

        @event.listens_for(db.connection(), "before_cursor_execute")
        def count_reads(_connection, _cursor, sql, *_args):
            if sql.lstrip().upper().startswith("SELECT") and "departments" in sql:
                reads.append(sql)

        assert accounts.end_sessions(db, owner, actor=actor, correlation_id="end-devices") == len(ordinary) + 1
        db.flush()
        assert len(reads) <= 1

    with transaction(h.app.state.engine, write=True) as db:
        targets = ordinary | {support_id}
        assert db.execute(delete(m.Session).where(m.Session.id.in_(targets))).rowcount == len(targets)
    with transaction(h.app.state.engine) as db:
        rows = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action == "auth.session_revoke", m.AuditEvent.target_id.in_(targets))).all()
        assert len(rows) == len(targets) and {row.target_id for row in rows} == targets
        paths = {}
        for row in rows:
            support = row.target_id == support_id
            check_envelope(row, organisation if support else home, support_department if support else department,
                           row.target_id, owner, h.seed["identities"]["admin"], grant["id"] if support else None,
                           "end-devices")
            assert row.reason == "Session revoked"
            assert row.detail["person_id"] == (None if support else person)
            paths[row.target_id] = f"/api/audit/{row.id}"

    support_path = paths[support_id]
    shown = admin.get(support_path)
    assert shown.status_code == 200 and shown.json()["detail"]["identity_id"] == owner
    assert person not in shown.text and grant["id"] not in shown.text
    h.get("admin", support_path, status=404)
    h.clients.pop("operator").close()
    identity(h, "another-operator", ["operator"])
    ordinary_path = paths[min(ordinary)]
    assert h.get("operator", ordinary_path)["detail"]["identity_id"] == owner
    h.get("operator", support_path, status=404)
    h.get("another-operator", ordinary_path, status=404)


def test_ordinary_sessions_keep_only_fixed_labels_and_no_support_fields(h):
    client = anonymous(h)
    client.headers.update({"x-support-grant-id": "untrusted", "x-impersonator-id": "untrusted",
                           "user-agent": "Firefox/100 Windows Private marker"})
    signed_in = client.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD})
    assert signed_in.status_code == 200
    owner = h.seed["identities"]["staff"]
    with transaction(h.app.state.engine) as db:
        person_id = db.get(m.Identity, owner).person_id
        session_id = db.scalar(select(m.Session.id).where(
            m.Session.token_hash == auth.digest(client.cookies["rota_session"])))
    signed_out = client.post("/auth/logout", headers={"x-csrf-token": client.cookies["rota_csrf"]})
    client.close()
    assert signed_out.status_code == 200
    with transaction(h.app.state.engine) as db:
        rows = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == session_id,
                                                    m.AuditEvent.action.in_(auth.SESSION_EVENT_REASONS))).all()
        assert sorted(row.action for row in rows) == ["auth.sign_in", "auth.sign_out"]
        for row in rows:
            login = row.action == "auth.sign_in"
            check_envelope(row, h.seed["organisation_id"], h.seed["department_id"], session_id, owner, owner, None,
                           (signed_in if login else signed_out).headers["x-correlation-id"])
            assert row.detail == {"identity_id": owner, "session_id": session_id, "person_id": person_id,
                                  "device_label": "Firefox / Windows / Desktop", "network_label": None,
                                  **({"method": "password"} if login else {})}
