"""A support session against every route: no write is accepted, and no read says why anyone is away or what they pay."""
from datetime import date, timedelta

import pytest
from sqlalchemy import select, text

from apps.api import models as m
from apps.api.services import checkouts
from apps.api.db import transaction
from .api_refusal_sweep import ATTEMPT_RECORDS, RECEIPTS, changed, headers, prepared, stored, worlds  # noqa: F401
from .api_route_cases import ROUTES
from .api_security_support import END, LOCAL_LEAVE_REASON, PEER_LEAVE_REASON, START, enumerate_routes, seed_security_world, text_body
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS, PUBLIC_ROUTES, _dynamic_params, _resolve_path
from .test_billing_invoices import payment, platform_path, set_up
from .test_billing_plans import save_plan
from .test_events import definition, event, event_type, input_of, occurrences, value
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

OPERATOR = OTHER + "operator"
LEAVE_TYPE, CATEGORY = "SYNTHETIC_LEAVE_TYPE_77k", "sick"
# The department's list of leave types names them all, and nobody who took one.
TYPED = "SYNTHETIC_TYPED_WHY_AWAY_"  # what somebody types while they decide, change or cover an absence
# What the approval does not offer: the organisation's billing, and a way into its online events.
CHOSEN, REFUSED, JOIN = "SYNTHETIC_PLAN_CHOICE_81p", "PLAN_LIMIT_REACHED", "https://meet.example.test/synthetic-join-55q"
EVENT_TYPE_LISTS = {"/api/event-types", "/api/catalogues", "/api/bulk/collections"}
# What the organisation told the biller, and why it was done: the audit log of the department keeps the reasons.
BILLED = {"name": "SYNTHETIC_BUYER_62c", "tax_number": "SYNTHETIC_TAX_62c", "reference": "SYNTHETIC_BANK_62c"}
BILLED_WHY = {name: f"SYNTHETIC_WHY_{name.upper()}_62c" for name in ("details", "plan", "payment")}
CARD = "Paid online with"  # the reason noted with a card payment
# An event for one person, such as a meeting after sick leave.
PRIVATE = {name: f"SYNTHETIC_PRIVATE_EVENT_{name.upper()}_29w" for name in ("heading", "description", "place")}
PRIVATE_TYPE = "SYNTHETIC_PRIVATE_EVENT_TYPE_29w"
PRIVATE_DETAILS = (PRIVATE["description"], PRIVATE["place"])
# It blocks duties, so whoever reads a check or a person's timeline reads its title there. The approval question says so.
TITLE_READS = {"/api/people/{person_id}/timeline", "/api/timeline", "/api/publications/{publication_id}/coverage"} | {
    "/api/workspaces/{workspace_id}/" + part for part in ("fix-list", "fix-list/export", "rule-map", "rules-explained", "score-review",
                                                         "shifts/{shift_id}/rules", "summary")}
LEAVE_TYPE_LISTS = {"/api/leave-types", "/api/catalogues", "/api/bulk/collections"}


def into_support(engine, seed):
    """Move the other organisation's signed-in operator into an approved support session of this department."""
    who = seed["identities"][OPERATOR]
    with transaction(engine, write=True) as db:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {"id": seed["organisation_id"]})
        grant = m.SupportGrant(department_id=seed["department_id"], requested_by=who, reason="Synthetic support", hours=4,
                               decided_by=seed["identities"]["admin"], decided_at=m.now(), expires_at=m.now() + timedelta(hours=4))
        db.add(grant)
        db.flush()
        sessions = db.scalars(select(m.Session).where(m.Session.identity_id == who, m.Session.revoked.is_(False))).all()
        assert sessions
        for session in sessions:
            session.department_id, session.support_grant_id = seed["department_id"], grant.id


# What a support session does to itself (tests/test_support_access.py).
ITS_OWN = {("HEAD", "/auth/session"), ("POST", "/auth/refresh"), ("POST", "/auth/logout")}


@pytest.mark.parametrize("key", sorted(set(ROUTES) - ITS_OWN), ids=" ".join)
def test_a_valid_write_is_refused_to_support(prepared, key):  # noqa: F811
    method, template = key
    world, case = prepared(ROUTES[key], method, template)
    client = world.client(OPERATOR)
    into_support(world.owner, world.setup.seed)
    before = stored(world)
    sent = {**case.options, **({"json": case.body} if case.body is not None else {})}
    reply = client.request(method, template.format_map(case.path), params=case.params,
                           **{**sent, "headers": {**headers(world, client), **sent.get("headers", {})}})
    assert (reply.status_code, reply.json()["error"]["code"]) == (403, "SUPPORT_READ_ONLY"), reply.text
    assert changed(before, stored(world), ATTEMPT_RECORDS | RECEIPTS) == []


def type_reasons(h, owner, person):
    """Say why somebody is away in every command that records, decides or covers an absence, or offers a duty. Returns the texts by command."""
    typed = {}

    def why(kind):
        return typed.setdefault(kind, f"{TYPED}{kind.replace('.', '_')}_{len(typed)}")

    def at(day, clock="08:00"):
        return f"2026-12-{day:02d}T{clock}:00+02:00"

    def leave(day):
        return h.command("staff", "request.create", {"person_id": h.seed["people"][0], "kind": "leave", "start": at(day),
                                                     "end": at(day, "12:00"), "private_reason": "Synthetic private note"})["record"]

    def away(day):
        return h.command("coordinator", "availability.record", {"person_id": person, "kind": "recorded_leave", "start": at(day),
                                                                "end": at(day, "12:00"), "private_reason": "Synthetic private note"})["record"]
    asked, one, two = leave(1), leave(2), leave(3)
    h.command("approver", "request.decide", {"decision": "approve", "reason": why("request.decide")}, asked["id"], asked["revision"])
    h.command("approver", "request.decide_many", {"decision": "reject", "reason": why("request.decide_many"), "items": [
        {"id": row["id"], "expected_revision": row["revision"], "source": "request"} for row in (one, two)]})
    row = away(4)
    row = h.command("coordinator", "availability.update", {"start": at(5), "end": at(5, "12:00"), "reason": why("availability.update")},
                    row["id"], row["revision"])["record"]
    h.command("coordinator", "availability.retract", {"reason": why("availability.retract")}, row["id"], row["revision"])
    row = away(6)
    people = {entry["id"]: entry for entry in h.get("coordinator", "/api/catalogues")["people"]}
    # One text for the whole bulk change: the entry of the person's title carries it too.
    h.command("coordinator", "bulk.apply", {"reason": why("bulk.apply"), "items": [
        {"item_kind": "availability.update", "target_id": row["id"], "expected_revision": row["revision"],
         "payload": {"start": at(7), "end": at(7, "12:00"), "reason": "Synthetic inner reason"}},
        {"item_kind": "catalogue.update", "target_id": person, "expected_revision": people[person]["revision"],
         "payload": {"catalogue": "people"}, "changes": [{"field": "title", "value": "Synthetic bulk title"}]}]})
    rota = h.shift(h.workspace("Synthetic covered rota", "2026-12-13", "2026-12-20"), start=at(14), end=at(14, "12:00"), people=[person])["workspace"]
    publication = h.publish(rota)["publication_id"]
    shift, = h.get("coordinator", f"/api/publications/{publication}")["snapshot"]["shifts"]
    # No separate absence reason: this text is also kept as the absence's own.
    h.command("coordinator", "publication.change", {"kind": "absence", "shift_id": shift["id"], "reason": why("publication.change"),
                                                    "assignment_id": shift["participants"][0]["id"]}, publication)
    rota = h.shift(h.workspace("Synthetic swapped rota", "2026-12-20", "2026-12-27"), start=at(21), end=at(21, "12:00"))["workspace"]
    publication = h.publish(rota)["publication_id"]
    shift, = h.get("coordinator", f"/api/publications/{publication}")["snapshot"]["shifts"]
    with transaction(owner, write=True) as db:  # somebody signed in who can take the duty
        colleague = m.Identity(issuer="local-development", subject="synthetic_colleague", display_name="Synthetic colleague", person_id=person)
        db.add(colleague)
        db.flush()
        db.add(m.RoleBinding(identity_id=colleague.id, department_id=h.seed["department_id"], role="staff", starts_on=date(2020, 1, 1)))
    h.command("staff", "swap.offer", {"kind": "give", "publication_id": publication, "assignment_id": shift["participants"][0]["id"],
        "expires_at": (m.now() + timedelta(hours=6)).isoformat(), "reason": why("swap.offer")})
    # Adding, changing and cancelling a whole event, and adding an announcement: the forms ask what changed.
    def catalogued(kind, value, reason, row=None):
        return h.command("coordinator", "catalogue.update" if row else "catalogue.create", {"catalogue": kind, "value": value, "reason": why(reason)},
                         *((row["id"], row["revision"]) if row else ()))["record"]
    kind_of_event = event_type(h, name="Synthetic later type")
    row = catalogued("events", value(kind_of_event), "catalogue.create")
    catalogued("events", input_of(definition(h, row), cancelled=True), "catalogue.update", row)
    catalogued("department_content", {"name": "Synthetic notice", "description": "Synthetic notice", "starts_on": "2020-01-01",
                                      "audience": {"everyone": True}, "notify": False}, "catalogue.create.notice")
    # An answer on an event for one person: the web app sends a fixed text, another client can send any.
    occurrence, = [row for row in occurrences(h) if row["data"]["heading"] == PRIVATE["heading"]]
    h.command("staff", "event.rsvp", {"response": "not_going", "reason": why("event.rsvp")}, occurrence["id"], occurrence["revision"])
    return typed


def billed(h, owner):
    """A plan, billing details, an invoice and a payment, each with its typed reason."""
    set_up(h)
    plan = save_plan(h)
    h.command("billing", "billing.details.save", {"name": BILLED["name"], "tax_number": BILLED["tax_number"], "reason": BILLED_WHY["details"]})
    h.command("billing", "billing.plan.choose", {"trial": False, "subscription_revision": None, "reason": BILLED_WHY["plan"]}, plan["id"], plan["revision"])
    paid = h.client("operator").post(platform_path(h) + "/payments", json={**payment(h, 57500, BILLED["reference"]), "reason": BILLED_WHY["payment"]})
    assert paid.status_code == 200 and paid.json()["invoices"], paid.text
    with transaction(owner, write=True) as db:
        page = m.BillingCheckout(organisation_id=h.seed["organisation_id"], provider="moyasar", live=False, token="synthetic", url="",
                                 reference="synthetic", amount_minor=1, currency="SAR", expires_at=m.now(), opened_by=h.seed["identities"]["billing"])
        db.add(page)
        db.flush()
        checkouts._audit(db, page)


def test_support_audit_omits_job_entitlements_before_selection(tenants, monkeypatch):  # noqa: F811
    from sqlalchemy import true

    from apps.api.db import bind_organisation
    from apps.api.services import home
    from apps.worker import score_check
    from .governance_support import identity

    h, owner, other, _ = tenants
    identity(h, OPERATOR, ["operator"], department=other["department_id"])
    h.client(OPERATOR)
    into_support(owner, h.seed)
    department, actor = h.seed["department_id"], h.seed["identities"]["coordinator"]
    with transaction(owner, write=True) as db:
        bind_organisation(db, h.seed["organisation_id"])
        for kind, error in (("extraction", "SCORE_AI_CONSENT"), ("test", "SCORE_PROVIDER_DISABLED"),
                            ("test", "ENTITLEMENT_QUOTA_EXCEEDED"), ("extraction", "ENTITLEMENT_INVALID")):
            job = m.ScoreCheckExtractionJob(id=m.uid(), department_id=department, requested_by=actor,
                                            kind=kind, state="failed", error_code=error)
            score_check._record_terminal(db, job)
        for error in ("FORBIDDEN", "ENTITLEMENT_QUOTA_EXCEEDED", "ENTITLEMENT_INVALID"):
            db.add(m.AuditEvent(department_id=department, actor_id=actor, action="command.refused",
                                reason="Command refused", correlation_id=m.uid(), outcome="denied",
                                detail={"command_kind": "job.create", "error_code": error}))

    filters = "?action=score_extraction&action=provider_test&action=command"
    path = "/api/audit" + filters
    events = h.get("auditor", path)["events"]
    assert len(events) == 7
    entitlements = {e["id"]: (e["action"], e["detail"]["error_code"]) for e in events
                    if e["detail"].get("error_code", "").startswith("ENTITLEMENT_")}
    assert set(entitlements.values()) == {
        ("provider_test.denied", "ENTITLEMENT_QUOTA_EXCEEDED"), ("score_extraction.denied", "ENTITLEMENT_INVALID"),
        ("command.refused", "ENTITLEMENT_QUOTA_EXCEEDED"), ("command.refused", "ENTITLEMENT_INVALID"),
    }
    hidden = set(entitlements)
    visible = {e["id"] for e in events} - hidden
    for fold in ("true", "false"):
        page = h.get(OPERATOR, path + "&limit=3&fold=" + fold)
        assert {e["id"] for e in page["events"]} == visible
        assert not page["has_more"] and page["next_cursor"] is None
        if fold == "true":
            assert page["changes"] == 3
    for ident in hidden:
        assert h.get("auditor", "/api/audit/" + ident)["id"] == ident
        h.get(OPERATOR, "/api/audit/" + ident, status=404)
    for phrase in ("Job quota exceeded", "Job entitlement invalid"):
        search = path + "&fold=true&q=" + phrase
        assert h.get("auditor", search)["changes"] == 1
        assert h.get(OPERATOR, search)["changes"] == 0
    for export in ("/api/audit.csv", "/api/audit.jsonl"):
        for role in ("auditor", OPERATOR):
            response = h.client(role).get(export + filters)
            assert response.status_code == 200
            for event in events:
                assert (event["correlation_id"] in response.text) == (role == "auditor" or event["id"] in visible)

    def recent(role):
        return {row["id"] for row in h.get(role, "/api/home")["recent_changes"]}

    # A previous deployment may already have cached the unfiltered history for this grant.
    with monkeypatch.context() as previous:
        previous.setattr(home, "_HOME_PROJECTION_VERSION", 27)
        previous.setattr(home.audit_log, "authentication_read_scope", lambda actor: true())
        assert len(recent(OPERATOR) & hidden) == 3  # Connection tests never appear on Home.
    assert len(recent("auditor") & hidden) == 3
    assert not recent(OPERATOR) & hidden
    assert len(recent(OPERATOR) & visible) == 2


@pytest.mark.timeout(300)
def test_no_read_tells_support_what_the_approval_leaves_out(tenants):  # noqa: F811
    """The department shows reasons in full, and an auditor there has just read them, so anything kept is warm."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)
    with transaction(owner, write=True) as db:
        kind = db.get(m.LeaveType, db.scalar(select(m.Availability.leave_type_id).where(m.Availability.person_id == h.seed["people"][0], m.Availability.leave_type_id.is_not(None)).limit(1)))
        kind.name, kind.revision, type_id = LEAVE_TYPE, kind.revision + 1, kind.id
        db.add(m.AuditEvent(department_id=h.seed["department_id"], actor_id=h.seed["identities"]["staff"], action="request.create",
                            target_id=m.uid(), reason="Absence reported", correlation_id="synthetic",
                            detail={"absence_category": CATEGORY}))
        for action, reason, detail in (("billing.plan.choose", CHOSEN, {}),
                                       ("command.refused", "Command refused", {"command_kind": "people.create", "error_code": REFUSED}),
                                       ("command.refused", "Command refused", {"command_kind": "billing.details.save", "error_code": CHOSEN}),
                                       ("command.refused", "Command refused", {"command_kind": "billing.subscription.end", "error_code": CHOSEN})):
            db.add(m.AuditEvent(department_id=h.seed["department_id"], actor_id=h.seed["identities"]["admin"], action=action,
                                target_id=m.uid(), reason=reason, correlation_id="synthetic", detail=detail))
        for_all = db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.department_id == h.seed["department_id"])).all()
        assert for_all
        for occurrence in for_all:
            occurrence.data = {**occurrence.data, "audience": {"everyone": True}, "format": "online", "url": JOIN}
    # On a duty of that person, so that every check names it.
    event(h, event_type(h, name=PRIVATE_TYPE, rsvp=True, blocks_duties=True), **PRIVATE, audience={"person_ids": [h.seed["people"][0]]})
    typed = type_reasons(h, owner, h.seed["people"][1])
    billed(h, owner)
    auditor, support = h.client("auditor"), h.client(OPERATOR)
    into_support(owner, h.seed)
    assert support.get("/api/me").json()["department"]["leave_reason_display"] == "none"
    listed = {row["data"]["heading"]: row for row in support.get("/api/events/occurrences", params={"starts_on": START, "ends_on": END}).json()["occurrences"]}
    hidden = listed["Private event"]
    assert set(listed) == {"Private event", "Synthetic meeting"} and hidden["start"] and hidden["end"] and hidden["audience_summary"] != "Everyone"
    bills = {path.format(organisation_id=h.seed["organisation_id"]) for method, path, _ in enumerate_routes(h.app)
             if method == "GET" and "billing" in path}
    assert bills >= {"/api/billing", "/api/billing/account", "/api/billing/plans", "/api/billing/settings", platform_path(h) + "/billing"}
    problems, told = [f"{path} opens to support" for path in sorted(bills) if support.get(path).status_code != 403], set()
    for path in sorted(path for method, path, _ in enumerate_routes(h.app) if method == "GET" and ("GET", path) not in PUBLIC_ROUTES):
        spec = GET_EXPECTATIONS[path]
        if spec.expected_status("auditor") != 200:
            continue
        address, params = _resolve_path(path, world, spec), {**spec.params, **_dynamic_params(world, path)}
        secrets = (LOCAL_LEAVE_REASON, PEER_LEAVE_REASON, f'"absence_category":"{CATEGORY}"', *typed.values(), CHOSEN, REFUSED, JOIN, *PRIVATE_DETAILS, *BILLED.values(), *BILLED_WHY.values(), CARD,
                   *(() if path in EVENT_TYPE_LISTS else (PRIVATE_TYPE,)), *(() if path in LEAVE_TYPE_LISTS else (LEAVE_TYPE, type_id)))
        shown = text_body(auditor.get(address, params=params))
        secrets += () if path in TITLE_READS else (PRIVATE["heading"],)
        told |= {secret for secret in secrets if secret in shown}
        reply = support.get(address, params=params)
        if reply.status_code != 200:
            problems.append(f"{path}: {reply.status_code} {reply.text[:120]}")
        problems += [f"{path} tells support {secret}" for secret in secrets if secret in text_body(reply)]
    # A payment is noted in the organisation's first department, which every department reads among the organisation's own changes.
    everywhere = {"group": "organisation", "limit": 100}
    noted, shown = (text_body(client.get("/api/audit", params=everywhere)) for client in (auditor, support))
    told |= {reason for reason in (*BILLED_WHY.values(), CARD) if reason in noted}
    problems += [f"the organisation's changes tell support {secret}" for secret in (*BILLED.values(), *BILLED_WHY.values(), CARD, CHOSEN) if secret in shown]
    for path, search in (("/api/audit", {"limit": 100}), ("/api/audit", {"fold": True}), ("/api/audit.csv", {}), ("/api/audit.jsonl", {})):
        nothing = support.get(path, params={**search, "q": "nothing holds these words"})  # once: exports are limited per minute
        assert nothing.status_code == 200, nothing.text
        for command, text_typed in typed.items():
            found, hidden = (text_body(client.get(path, params={**search, "q": text_typed})) for client in (auditor, support))
            if text_typed not in found:
                problems.append(f"{path} {search}: the auditor no longer finds the reason of {command}")
            if hidden != text_body(nothing):
                problems.append(f"{path} {search}: a search tells support that the words of {command} are there")
    assert PRIVATE["heading"] in text_body(support.get("/api/timeline", params={**GET_EXPECTATIONS["/api/timeline"].params, **_dynamic_params(world, "/api/timeline")}))
    assert told >= {*BILLED_WHY.values(), CARD, LEAVE_TYPE, PEER_LEAVE_REASON, *typed.values(), CHOSEN, REFUSED, JOIN, *PRIVATE_DETAILS, PRIVATE_TYPE, PRIVATE["heading"]}, "the auditor reads them, so this test can fail"
    assert not problems, "\n".join(problems)
