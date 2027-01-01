"""The operator reads only proven platform actions, even with two organisations on one database."""
import base64
from datetime import UTC, datetime, timedelta
import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import platform_audit
from packages.contracts import schemas as s
from .governance_support import identity
from .test_accounts import anonymous
from .test_billing_invoices import pay, set_up
from .test_billing_plans import choose, save_plan
from .test_platform_organisations import REASON, harbour, owner_engine, platform, post, runtime  # noqa: F401
from .test_support_access import OURS, adopt, ask, decide, inside  # noqa: F401

PATH = "/api/platform/audit"
PRIVATE = "SYNTHETIC-PRIVATE-CANARY"
WHEN = datetime(2026, 5, 1, 23, 59, 59, 999999, tzinfo=UTC)


def page(client, org, **params):
    reply = client.get(PATH, params={"organisation_id": org, **params})
    assert reply.status_code == 200, reply.text
    assert "no-store" in reply.headers["cache-control"]
    assert set(reply.json()) == {"events", "next_cursor"}
    return reply.json()


def event(h, **overrides):
    return m.AuditEvent(**{
        "department_id": h.seed["department_id"], "actor_id": h.seed["identities"]["operator"],
        "action": "organisation.pause", "target_id": h.seed["organisation_id"], "created_at": WHEN,
        "reason": PRIVATE, "correlation_id": PRIVATE, "ip_address": "192.0.2.12", "user_agent": PRIVATE,
        "request_id": PRIVATE, "trace_id": PRIVATE, "before_summary": {"name": PRIVATE},
        "after_summary": {"secret": PRIVATE}, "detail": {"platform": True, "target_label": PRIVATE},
        **overrides,
    })


def test_real_platform_writes_and_adjacent_tenant_ownership(harbour, owner_engine):
    h, org, admin = harbour
    home, operator = h.seed["organisation_id"], h.client("operator")
    post(h, f"/{org}/pause")
    post(h, f"/{org}/reactivate")
    assert admin.get(PATH, params={"organisation_id": org}).status_code == 403
    with transaction(owner_engine, write=True) as db:
        there = db.scalar(select(m.Department.id).where(m.Department.organisation_id == org))
        db.add_all([
            event(h, organisation_id=org, target_id=org),
            event(h, organisation_id=home, department_id=there, target_id=home),
            event(h, organisation_id=home, department_id=there, target_id=org),
            event(h, organisation_id=org, department_id=there, target_id=home),
            event(h, organisation_id=None, department_id=there, target_id=home),
        ])

    listing = page(operator, org)
    assert sorted(e["action"] for e in listing["events"]) == [
        "organisation.create", "organisation.pause", "organisation.reactivate"]
    assert listing["next_cursor"] is None
    assert all(e["outcome"] is None for e in listing["events"])
    assert page(operator, home) == {"events": [], "next_cursor": None}
    for canary in (org, home, there, REASON, PRIVATE, "Harbour", "Avery", "avery.quill", *h.seed["identities"].values()):
        assert canary not in json.dumps(listing)


def test_only_requesting_operator_actions_survive_support_projection(inside):
    h, org, admin, grant, client = inside
    assert client.get(PATH, params={"organisation_id": org}).status_code == 403
    left = client.post(OURS + "/leave")
    assert left.status_code == 200
    adopt(client, left)
    decide(admin, grant, "end")
    second = ask(h, org)
    post(h, f"/{org}/support/{second['id']}/end")

    listing = page(client, org)
    actions = [e["action"] for e in listing["events"]]
    assert sorted(actions) == ["organisation.create", "support.end", "support.leave",
                               "support.open", "support.request", "support.request"]
    assert {e["outcome"] for e in listing["events"] if e["action"].startswith("support.")} == {"success"}
    assert len({e["actor_reference"] for e in listing["events"]}) == 1
    for canary in (grant["id"], second["id"], REASON, org, h.seed["identities"]["operator"]):
        assert canary not in json.dumps(listing)


def test_operator_payment_but_no_checkout_or_action_lookalikes(h):
    set_up(h)
    choose(h, save_plan(h, price_minor=7654321, person_price_minor=0))
    pay(h, 7654321, PRIVATE)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(event(h, detail={"platform": value}) for value in (False, "true", 1, None, "yes"))
        db.add_all(event(h, action=name) for name in (
            "auth.sign_in", "organisation.settings", "organisation.create.extra", "request.create",
            "account.invite", "account.resend", "support.request", "support.approve", "billing.plan.choose"))
        db.add_all([
            event(h, action="organisation.create", detail={}),
            event(h, action="organisation.reactivate", detail={"platform": True, "maintenance": True}),
            event(h, action="organisation.payment.record", detail={"provider": "online"}),
            event(h, action="organisation.payment.record", detail={"provider": "online", "platform": True}),
            event(h, outcome=PRIVATE[:16]),
            event(h, impersonator_id=h.seed["identities"]["staff"]),
            event(h, support_grant_id=str(uuid4())),
            event(h, action="support.request", detail={"requested_by": h.seed["identities"]["operator"]}),
        ])
    listing = page(h.client("operator"), h.seed["organisation_id"])
    assert [e["action"] for e in listing["events"]] == ["organisation.payment.record"]
    assert PRIVATE not in json.dumps(listing) and "7654321" not in json.dumps(listing)


def test_only_direct_operator_sessions_can_read_even_a_known_organisation(h):
    for role in set(s.ROLE_NAMES) - {"operator"}:
        if role not in h.seed["identities"] and role not in (s.INSTALLATION_ADMIN_ROLE, s.BILLING_ROLE):
            identity(h, role, [role])
        for org in (h.seed["organisation_id"], str(uuid4())):
            reply = h.client(role).get(PATH, params={"organisation_id": org})
            assert (reply.status_code, reply.json()["error"]["code"]) == (403, "FORBIDDEN")
    assert anonymous(h).get(PATH, params={"organisation_id": h.seed["organisation_id"]}).status_code == 401
    assert h.client("operator").get(PATH, params={"organisation_id": str(uuid4())}).status_code == 404

    # Even a delegated actor carrying an operator role must not reach the tenant read.
    for grant in ("agent_grant_id", "support_grant_id"):
        actor = Actor(h.seed["identities"]["operator"], h.seed["department_id"], h.seed["organisation_id"],
                      PRIVATE, frozenset({"operator"}), None, str(uuid4()), **{grant: str(uuid4())})
        with pytest.raises(Problem) as caught:
            platform_audit.listing(h.app.state.engine, lambda db, who=actor: who, h.settings,
                                   s.PlatformAuditQuery(organisation_id=str(uuid4())))
        assert (caught.value.status, caught.value.code) == (403, "FORBIDDEN")


def test_tied_pages_actor_filter_and_substitution(harbour, owner_engine):
    h, adjacent, _ = harbour
    org = h.seed["organisation_id"]
    other = identity(h, "second_operator", ["operator"])
    operator = h.client("operator")
    ids = [str(UUID(int=n)) for n in (1, 2, 3, 4)]
    with transaction(owner_engine, write=True) as db:
        db.add_all([
            event(h, id=ids[1], organisation_id=org, actor_id=other, outcome="denied"),
            event(h, id=ids[2], outcome="failure"),
            event(h, id=ids[0], outcome="success"),
            event(h, id=ids[3], created_at=WHEN + timedelta(microseconds=1), action="organisation.reactivate"),
        ])

    all_events = page(operator, org)["events"]
    assert [e["outcome"] for e in all_events] == [None, "failure", "denied", "success"]
    assert len({e["reference"] for e in all_events}) == 4
    assert all(set(e) == {"reference", "created_at", "action", "actor_reference", "outcome"} for e in all_events)
    assert all_events[1]["created_at"] == "2026-05-01T23:59:59.999999Z"
    assert page(operator, org, start="2026-05-01", end="2026-05-01")["events"] == all_events[1:]
    assert page(operator, org, start="2026-05-02")["events"] == all_events[:1]
    assert page(operator, org, outcome="failure")["events"] == all_events[1:2]
    assert page(operator, org, action=["organisation.pause", "support.request"])["events"] == all_events[1:]
    ref = all_events[2]["actor_reference"]
    assert page(operator, org, actor_reference=ref)["events"] == all_events[2:3]
    assert page(operator, org, actor_reference=ref, outcome="success")["events"] == []

    first = page(operator, org, limit=2)
    cursor = first["next_cursor"]
    assert first["events"] == all_events[:2]
    assert page(operator, org, limit=2, cursor=cursor) == {"events": all_events[2:], "next_cursor": None}
    assert first == page(operator, org, limit=2)

    payload = cursor.split(".")[1]
    decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
    assert set(json.loads(decoded).values()) == {all_events[1]["reference"], WHEN.isoformat()}
    for canary in (PRIVATE, "192.0.2.12", org, other, h.seed["department_id"], *ids, *h.seed["identities"].values()):
        assert canary not in decoded + json.dumps(all_events)

    params = {"organisation_id": org, "limit": 2, "cursor": cursor}
    for change in ({"organisation_id": adjacent}, {"action": "organisation.pause"}, {"outcome": "denied"},
                   {"actor_reference": ref}, {"start": "2026-05-01"}, {"end": "2026-05-02"}, {"limit": 1},
                   {"cursor": cursor + "A"}, {"cursor": cursor.replace("v1.", "v2.")}):
        reply = operator.get(PATH, params={**params, **change})
        assert (reply.status_code, reply.json()["error"]["code"]) == (422, "INVALID_CURSOR")

    second = h.client("second_operator")
    assert second.get(PATH, params=params).status_code == 422
    assert second.get(PATH, params={"organisation_id": org, "actor_reference": ref}).status_code == 422
    for scope, invalid in ((adjacent, ref), (org, other), (org, all_events[0]["reference"]), (org, ref + "A")):
        reply = operator.get(PATH, params={"organisation_id": scope, "actor_reference": invalid})
        assert (reply.status_code, reply.json()["error"]["code"]) == (422, "INVALID_REFERENCE")


def test_required_unambiguous_organisation_and_bounded_filters(h):
    client = h.client("operator")
    org = h.seed["organisation_id"]
    assert client.get(PATH).status_code == 422
    for invalid in ({"organisation_id": ""}, {"organisation_id": "invalid"}, {"organisation_id": [org, str(uuid4())]},
                    {"limit": 0}, {"limit": 101}, {"outcome": "unknown"}, {"actor_id": org},
                    {"action": "auth.sign_in"}, {"action": ["organisation.create", "account.invite"]},
                    {"start": "2026-05-02", "end": "2026-05-01"}, {"start": "1900-01-01"},
                    {"cursor": ""}, {"cursor": "x" * 513}):
        reply = client.get(PATH, params={"organisation_id": org, **invalid})
        assert reply.status_code == 422, (invalid, reply.text)


def test_one_indexed_page_across_departments_without_loading_private_columns(h):
    engine, org = h.app.state.engine, h.seed["organisation_id"]
    with transaction(engine, write=True) as db:
        sibling = m.Department(organisation_id=org, name=PRIVATE)
        db.add(sibling)
        db.flush()
        db.add_all([event(h), event(h, department_id=sibling.id, action="organisation.reactivate")])
        db.add_all(event(h, action="request.create", detail={}) for _ in range(50))

    reads = []

    def capture(conn, cursor, statement, parameters, context, many):
        if "FROM audit_events" in statement:
            reads.append((statement, parameters))

    operator = h.client("operator")
    sql_event.listen(engine, "before_cursor_execute", capture)
    try:
        result = page(operator, org, limit=2)
    finally:
        sql_event.remove(engine, "before_cursor_execute", capture)
    assert sorted(e["action"] for e in result["events"]) == ["organisation.pause", "organisation.reactivate"]
    (statement, parameters), = reads
    assert "LIMIT" in statement and "identities" not in statement
    projection = statement.split("FROM")[0]
    assert all(name not in projection for name in ("detail", "reason", "summary", "target_id", "request_id"))
    with engine.connect() as conn:
        plan = [row[-1] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)]
    assert any("SEARCH audit_events USING INDEX" in step for step in plan), plan
