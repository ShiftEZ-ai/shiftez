"""Hosted checkout audit evidence follows the saved page and each newly recorded payment."""
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.request_context import get_request_context
from apps.api.services import checkouts
from .governance_support import identity
from .test_billing_online_payment import KEY, connect, notify, open_page, owing, provider, run_worker  # noqa: F401
from .test_billing_plans import SELLER
from .test_organisation_isolation import OTHER, second_organisation
from .test_support_access_sweep import OPERATOR, into_support

OPEN = "billing.checkout.open"
PAID = "organisation.payment.record"
CHECKOUT = "/api/billing/checkout"
REFRESH = CHECKOUT + "/refresh"


def events(h, action):
    with transaction(h.app.state.engine) as db:
        return db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == action)).all()


def check_envelope(h, row, checkout_id):
    assert row.organisation_id == h.seed["organisation_id"]
    assert row.department_id == h.seed["department_id"]
    assert row.actor_id == h.seed["identities"]["billing"]
    assert row.support_grant_id is None and row.impersonator_id is None
    assert (row.outcome, row.schema_version, row.correlation_id) == ("success", 1, checkout_id)
    assert row.before_summary is None and row.after_summary is None


def check_request(row, reply):
    request_id = reply.headers["x-correlation-id"]
    assert (row.request_id, row.trace_id, row.ip_address, row.user_agent) == (
        request_id, request_id, "testclient", None)


def test_opening_a_saved_page_once_and_reusing_it(h, provider):
    owing(h)
    connect(h)
    reply = h.client("billing").post(CHECKOUT, headers={
        "user-agent": "https://pay.example.test/synthetic-private-page", "x-trace-id": KEY})
    assert reply.status_code == 200
    assert open_page(h) == reply.json()
    with transaction(h.app.state.engine) as db:
        checkout = db.scalars(select(m.BillingCheckout)).one()
    assert checkout.url == reply.json()["url"]
    opened, = events(h, OPEN)
    check_envelope(h, opened, checkout.id)
    assert (opened.target_type, opened.target_id) == ("billing_checkout", checkout.id)
    check_request(opened, reply)
    assert opened.detail == {} and opened.reason == "Opened an online payment page"
    assert not events(h, PAID)


def test_only_the_page_saved_during_competing_opens_is_audited(h, provider):
    owing(h)
    revision = connect(h)["record"]["revision"]
    provider.during_open = lambda: connect(h, revision)
    assert open_page(h, 409)["error"]["code"] == "CHECKOUT_CHANGED"
    assert not events(h, OPEN)

    provider.during_open = lambda: open_page(h)
    reply = open_page(h)
    stale, discarded, saved = provider.pages.values()
    assert reply["url"] == saved["url"] != discarded["url"]
    with transaction(h.app.state.engine) as db:
        checkout = db.scalars(select(m.BillingCheckout)).one()
    assert checkout.reference == saved["id"] != stale["id"]
    opened, = events(h, OPEN)
    assert opened.target_id == checkout.id
    check_envelope(h, opened, checkout.id)


def test_notice_records_only_new_confirmed_payments_with_the_original_opener(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    assert notify(h, page, status="paid").status_code == 204
    assert not events(h, PAID)
    provider.pay(page)
    page["status"] = "initiated"  # The next lookup sees the very same payment on a still open page.
    received = notify(h, page, actor_id=h.seed["identities"]["admin"])
    assert received.status_code == 204
    assert notify(h, page).status_code == 204
    with transaction(h.app.state.engine) as db:
        checkout_id = db.scalars(select(m.BillingCheckout.id)).one()
    paid, = events(h, PAID)
    check_envelope(h, paid, checkout_id)
    assert (paid.target_type, paid.target_id) == ("organisation", h.seed["organisation_id"])
    check_request(paid, received)
    assert paid.reason == "Paid online with Moyasar" and paid.detail == {"provider": "moyasar"}
    provider.pay(page)
    assert notify(h, page).status_code == 204
    assert len(events(h, PAID)) == 2


def test_refresh_and_worker_keep_the_opener_without_inventing_a_session(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    checkout, = events(h, OPEN)
    page, = provider.pages.values()
    provider.pay(page)
    page["status"] = "initiated"
    identity(h, "other_biller", ["billing"])
    reply = h.client("other_biller").post(REFRESH, headers={"user-agent": page["url"], "x-trace-id": page["id"]})
    assert reply.json() == {"received": 1}
    first, = events(h, PAID)
    check_envelope(h, first, checkout.target_id)
    check_request(first, reply)
    provider.pay(page)
    run_worker(h)
    run_worker(h)
    second, = [row for row in events(h, PAID) if row.id != first.id]
    check_envelope(h, second, checkout.target_id)
    assert second.request_id == second.trace_id == checkout.target_id
    assert second.ip_address is None and second.user_agent is None


def test_worker_audit_ignores_session_metadata_and_restores_context(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    with transaction(h.app.state.engine, write=True) as db:
        page = db.scalars(select(m.BillingCheckout)).one()
        db.info.update(request_id=page.token, trace_id=page.reference, user_agent=page.url, ip_address="192.0.2.4")
        assert get_request_context() is None
        checkouts._audit(db, page)
        assert get_request_context() is None
        assert db.info["user_agent"] == page.url
    paid, = events(h, PAID)
    assert paid.request_id == paid.trace_id == paid.correlation_id == page.id
    assert paid.user_agent is None and paid.ip_address is None


def test_audit_failure_rolls_back_the_checkout_or_payment_and_close(h, provider):
    owing(h)
    connect(h)

    def reject(_mapper, _connection, row):
        if row.action == rejected:
            raise Problem(409, "AUDIT_UNAVAILABLE", "Synthetic audit failure")

    rejected = OPEN
    event.listen(m.AuditEvent, "before_insert", reject)
    try:
        assert open_page(h, 409)["error"]["code"] == "AUDIT_UNAVAILABLE"
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(m.BillingCheckout)) is None
        assert not events(h, OPEN)
        rejected = PAID
        url = open_page(h)["url"]
        page = next(p for p in provider.pages.values() if p["url"] == url)
        provider.pay(page)
        reply = notify(h, page)
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "AUDIT_UNAVAILABLE"
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(m.BillingPayment)) is None
            assert db.scalars(select(m.BillingCheckout.closed)).one() is False
        assert not events(h, PAID)
    finally:
        event.remove(m.AuditEvent, "before_insert", reject)
    assert notify(h, page).status_code == 204
    assert len(events(h, OPEN)) == len(events(h, PAID)) == 1


def test_refusal_and_provider_errors_leave_no_success_evidence(h, provider):
    owing(h)
    connect(h)
    for path in (CHECKOUT, REFRESH):
        assert h.client("staff").post(path).status_code == 403
    assert not provider.asked
    provider.down = True
    open_page(h, 502)
    assert not events(h, OPEN)
    provider.down = False
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page, currency="USD")
    assert notify(h, page).status_code == 409
    assert len(events(h, OPEN)) == 1 and not events(h, PAID)


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_checkout_history_is_redacted_and_scoped_in_search_detail_and_exports(h, provider):
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed["identities"]["staff"]).password_hash)
        name = db.get(m.Organisation, h.seed["organisation_id"]).name
    h.seed["identities"].update(other["identities"])
    identity(h, OPERATOR, ["operator"], department=other["department_id"])
    owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page)
    wrong = page["callback_url"].replace(h.seed["organisation_id"], other["organisation_id"])
    assert notify(h, {"callback_url": wrong}).status_code == 404
    assert not events(h, PAID)
    token = page["callback_url"].rsplit("/", 1)[1]
    # A public callback can echo private provider data even in the request metadata.
    received = TestClient(h.app, base_url=h.settings.public_origin).post(
        page["callback_url"], json={"payload": "synthetic-private-error"},
        headers={"user-agent": page["url"], "x-trace-id": token})
    assert received.status_code == 204
    opened, = events(h, OPEN)
    paid, = events(h, PAID)
    private = (page["url"], page["id"], page["payments"][0]["id"], token, KEY, SELLER["name"],
               name, page["description"], "synthetic-private-error", "synthetic outage")

    def redacted(text):
        assert all(value not in text for value in private)
        assert not re.search(r"\b" + str(page["amount"]) + r"\b", text)

    auditor = h.client("auditor")
    for row in (opened, paid):
        redacted(repr({c.key: getattr(row, c.key) for c in row.__mapper__.columns}))
        detail = h.get("auditor", f"/api/audit/{row.id}")
        assert detail["reason"] == row.reason and detail["target_label"] is None
        redacted(str(detail))
    for q in (token, page["id"], page["payments"][0]["id"], KEY):
        assert not auditor.get("/api/audit", params={"q": q}).json()["events"]
    for query, row in (("opened a payment page", opened), ("Paid online with", paid)):
        matches = auditor.get("/api/audit", params={"q": query}).json()["events"]
        assert [match["id"] for match in matches] == [row.id]

    support = h.client(OPERATOR)
    into_support(engine, h.seed)
    assert support.post(CHECKOUT).status_code == support.post(REFRESH).status_code == 403
    outside = h.client(OTHER + "auditor")
    for path in ("/api/audit?group=organisation", "/api/audit?group=organisation&fold=true",
                 "/api/audit.csv?group=organisation", "/api/audit.jsonl?group=organisation"):
        reply = auditor.get(path)
        assert reply.status_code == 200 and OPEN in reply.text and PAID in reply.text
        redacted(reply.text)
        for reader in (outside, support):
            hidden = reader.get(path)
            assert hidden.status_code == 200 and OPEN not in hidden.text and PAID not in hidden.text
    for reader in (outside, support):
        for row in (opened, paid):
            assert reader.get(f"/api/audit/{row.id}?group=organisation").status_code == 404
    assert h.client("billing").get("/api/audit").status_code == 403
