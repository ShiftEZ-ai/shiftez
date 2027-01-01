"""Paying online: the provider's answer is the only proof of a payment, and it counts once."""
from datetime import timedelta
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import checkouts, payment_providers
from apps.worker import main as worker
from packages.contracts.schemas import MAX_DB_INT
from .api_command_cases import DATA_KEY_ATTR
from .test_billing_invoices import REASON, account, pay, platform_path, run_worker, set_up
from .test_billing_plans import SELLER, choose, save_plan
from .test_organisation_isolation import tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

KEY = "sk_test_synthetic_key"
LIVE_KEY = "sk_live_synthetic_key"
OTHER_KEY = "sk_test_alternate_key"


class FakeMoyasar:
    """The two documented calls, answered from memory."""

    def __init__(self):
        self.pages, self.asked, self.down, self.key = {}, [], False, KEY
        self.during_open = self.during_lookup = None

    def request(self, method, url, *, json=None, auth=None, timeout, follow_redirects):
        assert auth == (self.key, "") and timeout and not follow_redirects
        self.asked.append((method, url))
        if self.down:
            raise httpx.ConnectError("synthetic outage")
        if method == "POST":
            page = {"id": f"00000000-0000-4000-8000-{len(self.pages):012d}", "status": "initiated", "payments": [], **json}
            page["url"] = "https://pay.example.test/" + page["id"]
            self.pages[page["id"]] = page
            if self.during_open:
                change, self.during_open = self.during_open, None
                change()
            return httpx.Response(201, json=page)
        assert method == "GET"
        if self.during_lookup:
            change, self.during_lookup = self.during_lookup, None
            change()
        page = self.pages.get(url.rsplit("/", 1)[1])
        return httpx.Response(200, json=page) if page else httpx.Response(404, json={"type": "record_not_found"})

    def pay(self, page, status="paid", currency=None):
        page["payments"].append({"id": f"payment-{page['id']}-{len(page['payments'])}", "status": status,
                                 "amount": page["amount"], "currency": currency or page["currency"]})
        if status == "paid":
            page["status"] = "paid"


@pytest.fixture
def provider(h, monkeypatch):
    fake = FakeMoyasar()
    monkeypatch.setattr(payment_providers.httpx, "request", fake.request)
    object.__setattr__(h.settings, DATA_KEY_ATTR, "17" * 32)
    monkeypatch.setenv("ROTA_DATA_KEY", "17" * 32)
    return fake


def connect(h, revision=None, status=200, **changes):
    return h.command("operator", "billing.provider.save",
                     {"provider": "moyasar", "secret_key": KEY, "enabled": True, "reason": REASON, **changes}, None, revision, status)


def owing(h):
    set_up(h)
    choose(h, save_plan(h))
    return account(h)["balance_minor"]


def open_page(h, status=200):
    reply = h.client("billing").post("/api/billing/checkout")
    assert reply.status_code == status, reply.text
    return reply.json()


def assert_refresh(h, received, status, owed, mode=None):
    reply = h.client("billing").post("/api/billing/checkout/refresh")
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"received": received, "checkout_status": status, "balance_minor": owed,
                            "balance_minor_exact": str(owed), "currency": "SAR", "pay_online": mode}


def notify(h, page, **body):
    """As the provider sends it: with no session and no origin."""
    path = page["callback_url"].removeprefix(h.settings.public_origin)
    return TestClient(h.app, base_url=h.settings.public_origin).post(path, json=body)


def test_a_balance_is_paid_on_the_providers_page_and_recorded_once(h, provider):
    owed = owing(h)
    assert account(h)["pay_online"] is None and account(h)["checkout_status"] == "unavailable"
    connect(h)
    assert account(h)["pay_online"] == "test" and account(h)["checkout_status"] == "available"
    platform = h.get("operator", platform_path(h) + "/billing")
    assert platform["checkout_status"] == "unavailable" and platform["pay_online"] is None
    assert_refresh(h, 0, "available", owed, "test")
    assert provider.asked == []
    url = open_page(h)["url"]
    page, = provider.pages.values()
    assert url == page["url"] and (page["amount"], page["currency"]) == (owed, "SAR")
    assert open_page(h)["url"] == url and len(provider.pages) == 1, "a second press opens the same page"
    seen = account(h)
    assert seen["checkout_open"] and seen["checkout_status"] == "refresh_required"
    assert not any(value in json.dumps(seen) for value in (KEY, page["callback_url"], url, "key_hint", "secret_ciphertext"))
    assert_refresh(h, 0, "available", owed, "test")
    assert open_page(h)["url"] == url
    assert [method for method, _ in provider.asked] == ["POST", "GET", "GET", "GET"]
    h.clients.pop("billing").close()
    assert account(h)["checkout_status"] == "refresh_required"
    provider.pay(page)
    assert [notify(h, page).status_code for _ in range(3)] == [204, 204, 204]
    seen = account(h)
    assert seen["balance_minor"] == 0 and len(seen["payments"]) == 1 and not seen["checkout_open"]
    assert seen["invoices"][0]["status"] == "paid" and seen["checkout_status"] == "settled"
    assert open_page(h, 409)["error"]["code"] == "NOTHING_TO_PAY"


def test_hosted_payment_above_manual_limit_is_reused_and_settled_once(h, provider):
    set_up(h, tax_rate_bp=10_000)
    choose(h, save_plan(h, price_minor=MAX_DB_INT // 2 + 1, person_price_minor=0))
    connect(h)
    assert account(h)["balance_minor"] == MAX_DB_INT + 1
    url = open_page(h)["url"]
    assert open_page(h)["url"] == url
    page, = provider.pages.values()
    assert page["amount"] == MAX_DB_INT + 1
    provider.pay(page)
    assert [notify(h, page).status_code for _ in range(2)] == [204, 204]
    seen = account(h)
    assert seen["balance_minor"] == 0 and seen["invoices"][0]["status"] == "paid"
    assert [p["amount_minor"] for p in seen["payments"]] == [MAX_DB_INT + 1]


def test_aggregate_larger_than_bigint_stops_checkout_before_provider_io(h, provider):
    owed = owing(h)
    connect(h)
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(2):
            db.add(m.BillingPayment(organisation_id=h.seed["organisation_id"], received_on=m.now().date(),
                source="recorded", reference=f"correction-{i}", amount_minor=-(2**62 + 1)))
    seen = account(h)
    assert seen["balance_minor"] == owed + 2**63 + 2 and seen["pay_online"] is None
    assert seen["checkout_status"] == "unavailable" and seen["balance_minor_exact"] == str(owed + 2**63 + 2)
    assert_refresh(h, 0, "unavailable", owed + 2**63 + 2)
    error = open_page(h, 409)["error"]
    assert error["code"] == "CHECKOUT_AMOUNT_LIMIT" and "partial payment" in error["message"]
    assert not provider.asked


def test_oversized_payment_leaves_only_its_page_unsettled(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    pay(h, 1)
    open_page(h)
    first, second = provider.pages.values()
    provider.pay(first)
    first["payments"][0]["amount"] = 2**63
    provider.pay(second)

    reply = h.client("billing").post("/api/billing/checkout/refresh")
    assert reply.status_code == 502 and reply.json()["error"]["code"] == "PAYMENT_PROVIDER_UNAVAILABLE"
    seen = account(h)
    assert seen["checkout_open"] and seen["balance_minor"] == 0 and seen["checkout_status"] == "reconciliation_required"
    assert sorted(p["amount_minor"] for p in seen["payments"]) == [1, owed - 1]
    with transaction(h.app.state.engine) as db:
        assert db.scalars(select(m.BillingCheckout.reference).where(m.BillingCheckout.closed.is_(False))).one() == first["id"]


@pytest.mark.parametrize("captured,owed,status", [(300, 200, "open"), (500, 0, "paid")])
def test_notice_records_only_the_capture_and_refresh_does_not_repeat_it(h, provider, captured, owed, status):
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, price_minor=500, person_price_minor=0))
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    assert page["amount"] == 500
    provider.pay(page, "authorized")
    attempt, = page["payments"]
    assert notify(h, page).status_code == 204
    assert account(h)["payments"] == []

    attempt.update(status="captured", captured=captured)
    assert notify(h, page).status_code == 204
    seen = account(h)
    assert seen["checkout_open"] and seen["balance_minor"] == owed
    # Replay the same reference while the page can still be queried, then close it.
    assert_refresh(h, 0, "available" if owed else "settled", owed, "test" if owed else None)
    page["status"] = "paid"
    assert notify(h, page).status_code == 204
    seen = account(h)
    payment, = seen["payments"]
    invoice, = seen["invoices"]
    assert (payment["source"], payment["reference"], payment["amount_minor"]) == ("moyasar", attempt["id"], captured)
    assert (invoice["paid_minor"], invoice["status"], seen["balance_minor"]) == (captured, status, owed)
    assert not seen["checkout_open"]


def assert_payment_held(h, provider):
    asked = list(provider.asked)
    error = open_page(h, 409)["error"]
    assert error["code"] == "CHECKOUT_RECONCILIATION" and "Do not pay again" in error["message"]
    seen = account(h)
    assert seen["checkout_status"] == "reconciliation_required" and seen["pay_online"] is None and provider.asked == asked


@pytest.mark.parametrize("scenario", ["conflict_first", "conflict_last", "revised", "revised_after_hold"])
def test_conflicting_capture_rolls_back_only_its_page(h, provider, scenario):
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, price_minor=500, person_price_minor=0))
    saved = connect(h)["record"]
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page, "captured")
    attempt, = page["payments"]
    attempt["captured"] = 300
    assert notify(h, page).status_code == 204
    original = account(h)["payments"]

    # A sibling can be rolled back with the audit or never reached at all.
    page["status"] = "paid"
    attempt["captured"] = 500
    if scenario == "revised_after_hold":
        assert notify(h, page).status_code == 502
        assert_payment_held(h, provider)
    expected = "PAYMENT_AMOUNT_MISMATCH"
    if scenario in {"revised", "revised_after_hold"}:
        unchanged = connect(h, saved["revision"], secret_key=None)["record"]
        assert unchanged["revision"] == saved["revision"] + 1
        page["amount"] = 499
        expected = "PAYMENT_PAGE_UNCONFIRMED"
    another = {**attempt, "id": "another", "captured": 100}
    page["payments"].insert(1 if scenario == "conflict_first" else 0, another)
    reply = h.client("billing").post("/api/billing/checkout/refresh")
    assert reply.status_code == 502 and reply.json()["error"]["code"] == expected
    seen = account(h)
    assert seen["checkout_open"] and seen["balance_minor"] == 200 and seen["payments"] == original
    with transaction(h.app.state.engine) as db:
        db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "organisation.payment.record")).one()
        hold = db.scalars(select(m.BillingCheckout)).one().reconciliation
        assert len(hold["settlements"]) == 2 and all(ref not in json.dumps(seen) for ref in hold["settlements"])

    h.clients.pop("billing").close()
    assert_payment_held(h, provider)
    page["amount"] = 500
    page["payments"] = [{**attempt, "captured": 300}]
    assert notify(h, page).status_code == 502
    h.clients.pop("billing").close()
    assert_payment_held(h, provider)
    assert account(h)["payments"] == original
    with transaction(h.app.state.engine) as db:
        db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "organisation.payment.record")).one()

    page["payments"].append(another)
    assert_refresh(h, 1, "available", 100, "test")
    assert notify(h, page).status_code == 204
    seen = account(h)
    assert seen["balance_minor"] == 100 and sorted(p["amount_minor"] for p in seen["payments"]) == [100, 300]
    with transaction(h.app.state.engine) as db:
        assert len(list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "organisation.payment.record")))) == 2
    open_page(h)
    _, remaining = provider.pages.values()
    assert remaining["amount"] == 100
    provider.pay(remaining)
    assert_refresh(h, 1, "settled", 0)
    seen = account(h)
    assert seen["balance_minor"] == 0 and not seen["checkout_open"]
    assert sorted(p["amount_minor"] for p in seen["payments"]) == [100, 100, 300]


def test_missing_capture_keeps_the_page_open_for_sync(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page, "captured")
    page["status"] = "paid"
    assert notify(h, page).status_code == 502
    seen = account(h)
    assert seen["checkout_open"] and seen["balance_minor"] == owed and seen["payments"] == []

    assert_payment_held(h, provider)
    page["payments"][0]["captured"] = 300
    assert_refresh(h, 1, "available", owed - 300, "test")
    assert notify(h, page).status_code == 204
    seen = account(h)
    assert [payment["amount_minor"] for payment in seen["payments"]] == [300]
    assert seen["balance_minor"] == owed - 300 and not seen["checkout_open"]


def test_dispute_survives_expiry_and_rotation_and_blocks_a_different_matching_page(h, provider):
    owed = owing(h)
    saved = connect(h)["record"]
    open_page(h)
    first, = provider.pages.values()
    pay(h, 1)
    second = open_page(h)["url"]
    provider.pay(first, "captured")
    first["status"] = "paid"
    assert notify(h, first).status_code == 502
    assert_payment_held(h, provider)
    with transaction(h.app.state.engine, write=True) as db:
        held = db.scalar(select(m.BillingCheckout).where(m.BillingCheckout.reference == first["id"]))
        assert first["payments"][0]["id"] not in json.dumps(held.reconciliation)
        held.expires_at = m.now() - checkouts.LATE - timedelta(days=1)

    for key in (OTHER_KEY, LIVE_KEY, KEY):
        saved = connect(h, saved["revision"], secret_key=key)["record"]
        provider.key = key
        assert_payment_held(h, provider)
        if key == LIVE_KEY:
            assert not account(h)["checkout_open"]
            asked = list(provider.asked)
            assert_refresh(h, 0, "reconciliation_required", owed - 1)
            assert provider.asked == asked
    attempt, = first["payments"]
    first.update(status="expired", payments=[])
    assert notify(h, first).status_code == 502
    assert_payment_held(h, provider)
    first.update(status="paid", payments=[{**attempt, "captured": 300}])
    assert notify(h, first).status_code == 204
    assert account(h)["balance_minor"] == owed - 301
    assert open_page(h)["url"] != second
    assert list(provider.pages.values())[-1]["amount"] == owed - 301


def test_dispute_during_page_creation_prevents_returning_or_storing_the_url(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    first, = provider.pages.values()
    pay(h, 1)

    def dispute():
        provider.pay(first, "paid")
        first["payments"][0]["captured"] = 300
        assert notify(h, first).status_code == 502

    provider.during_open = dispute
    assert open_page(h, 409)["error"]["code"] == "CHECKOUT_RECONCILIATION"
    assert len(provider.pages) == 2
    with transaction(h.app.state.engine) as db:
        assert db.scalars(select(m.BillingCheckout.reference)).one() == first["id"]
    assert_payment_held(h, provider)


def test_pending_authorization_requires_a_matching_decline_before_reuse(h, provider):
    owing(h)
    connect(h)
    url = open_page(h)["url"]
    page, = provider.pages.values()
    provider.pay(page, "authorized")
    assert notify(h, page).status_code == 204
    assert_payment_held(h, provider)
    attempt, = page["payments"]
    page.update(status="failed", payments=[{**attempt, "status": "failed", "id": "other"}])
    assert notify(h, page).status_code == 502
    assert_payment_held(h, provider)
    page["payments"][0]["id"] = attempt["id"]
    assert notify(h, page).status_code == 204
    assert open_page(h)["url"] == url and len(provider.pages) == 1


def test_reconciliation_is_scoped_to_the_owning_organisation(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        db.add(m.BillingCheckout(organisation_id=h.seed["organisation_id"], provider="moyasar", live=False,
            token="synthetic", reference="first", url="https://pay.example.test/first", amount_minor=500,
            currency="SAR", expires_at=m.now(), opened_by=h.seed["identities"]["admin"], reconciliation={}))
    with transaction(owner) as db:
        assert checkouts.reconciliation_pending(db, h.seed["organisation_id"])
        assert not checkouts.reconciliation_pending(db, other["organisation_id"])


def test_a_notice_is_never_believed(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    assert notify(h, page, type="payment_paid", data={"status": "paid", "amount": owed}).status_code == 204
    provider.pay(page, "failed")
    assert notify(h, page).status_code == 204
    assert account(h)["balance_minor"] == owed and account(h)["payments"] == []
    asked = len(provider.asked)
    guessed = {**page, "callback_url": page["callback_url"][:-4] + "AAAA"}
    assert notify(h, guessed).status_code == 404
    assert notify(h, {"callback_url": h.settings.public_origin + "/api/billing/notices/not-an-id/token"}).status_code == 404
    assert len(provider.asked) == asked, "an unknown address asks the provider nothing"


def test_a_payment_whose_notice_never_came_is_found(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page)
    provider.down = True
    assert notify(h, page).status_code == 502, "the provider sends it again"
    assert run_worker(h) == 0 and account(h)["checkout_open"]
    provider.down = False
    assert_refresh(h, 1, "settled", 0)
    assert account(h)["balance_minor"] == 0
    assert_refresh(h, 0, "settled", 0)


def test_a_page_of_the_test_key_is_not_offered_or_asked_about_with_the_live_one(h, provider):
    owing(h)
    saved = connect(h)
    old = open_page(h)["url"]
    connect(h, saved["record"]["revision"], secret_key=LIVE_KEY)
    provider.key, provider.pages = LIVE_KEY, {}
    seen = account(h)
    assert seen["pay_online"] == "live" and not seen["checkout_open"] and seen["checkout_status"] == "available"
    provider.pages["taken"] = {}  # so the next page gets an id of its own
    assert open_page(h)["url"] != old
    page = list(provider.pages.values())[-1]
    provider.pay(page)
    assert notify(h, page).status_code == 204 and account(h)["balance_minor"] == 0


def test_a_page_without_an_answer_keeps_no_other_from_being_asked_about(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    pay(h, 1)
    open_page(h)
    lost, page = provider.pages.values()
    del provider.pages[lost["id"]]
    provider.pay(page)
    assert h.client("billing").post("/api/billing/checkout/refresh").status_code == 409
    assert account(h)["balance_minor"] == 0 and sorted(p["amount_minor"] for p in account(h)["payments"]) == [1, owed - 1]


def test_the_worker_asks_about_open_pages(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    provider.pay(*provider.pages.values())
    run_worker(h)
    assert account(h)["balance_minor"] == 0


def test_the_provider_being_away_charges_and_stores_nothing(h, provider):
    owing(h)
    connect(h)
    provider.down = True
    assert open_page(h, 502)["error"]["code"] == "PAYMENT_PROVIDER_UNAVAILABLE"
    assert not account(h)["checkout_open"]


def test_the_key_is_stored_encrypted_and_never_shown(h, provider):
    saved = connect(h)
    assert saved["record"]["key_hint"] == KEY[-4:] and saved["record"]["live"] is False
    assert KEY not in json.dumps(saved) and KEY not in json.dumps(h.get("operator", "/api/billing/settings"))
    kept = connect(h, saved["record"]["revision"], secret_key=None, enabled=False)["record"]
    assert kept["enabled"] is False and kept["key_hint"] == KEY[-4:]
    with transaction(h.app.state.engine) as db:
        assert KEY not in db.scalar(select(m.PaymentProviderSettings.secret_ciphertext))
        for row in (*db.scalars(select(m.AuditEvent)), *db.scalars(select(m.CommandReceipt)), *db.scalars(select(m.DefinitionHistory))):
            assert KEY not in repr({key.name: getattr(row, key.key) for key in row.__mapper__.columns})


def test_a_key_needs_the_servers_data_key_and_the_right_shape(h, provider):
    connect(h, status=422, secret_key="pk_test_publishable")
    assert connect(h, status=422, secret_key=None)["error"]["code"] == "PAYMENT_PROVIDER_KEY"
    object.__setattr__(h.settings, DATA_KEY_ATTR, "")
    assert connect(h, status=409)["error"]["code"] == "INTEGRATION_KEY_MISSING"


def test_a_refused_card_leaves_the_page_open_for_the_next_try(h, provider):
    owing(h)
    connect(h)
    url = open_page(h)["url"]
    page, = provider.pages.values()
    provider.pay(page, "failed")
    page["status"] = "failed"
    assert notify(h, page).status_code == 204
    assert open_page(h)["url"] == url and len(provider.pages) == 1
    provider.pay(page)
    assert notify(h, page).status_code == 204
    assert account(h)["balance_minor"] == 0 and len(account(h)["payments"]) == 1


def test_paid_without_its_payment_is_asked_again(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    page["status"] = "paid"
    assert notify(h, page).status_code == 502, "so the provider sends it again"
    assert account(h)["checkout_open"] and account(h)["payments"] == []
    provider.pay(page)
    assert notify(h, page).status_code == 204 and account(h)["balance_minor"] == 0


def test_all_attempts_are_confirmed_before_recording_a_payment(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page)
    provider.pay(page, "failed")
    attempt = page["payments"][-1]
    attempt["invoice_id"] = "00000000-0000-4000-8000-000000000002"
    assert notify(h, page).status_code == 502
    seen = account(h)
    assert seen["checkout_open"] and seen["balance_minor"] == owed and seen["payments"] == []
    attempt["invoice_id"] = page["id"]
    assert [notify(h, page).status_code for _ in range(2)] == [204, 204]
    seen = account(h)
    assert not seen["checkout_open"] and seen["balance_minor"] == 0 and len(seen["payments"]) == 1


def test_a_test_key_settles_nothing_on_a_real_deployment(h, provider):
    owed = owing(h)
    saved = connect(h)["record"]
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page)
    object.__setattr__(h.settings, "deployment", "production")
    assert h.get("operator", "/api/billing/settings")["test_keys"] is False
    assert notify(h, page).status_code == 204 and account(h)["balance_minor"] == owed
    assert account(h)["checkout_status"] == "reconciliation_required"
    assert open_page(h, 409)["error"]["code"] == "PAYMENT_PROVIDER_OFF"
    for key in (KEY, None):
        assert connect(h, saved["revision"], 422, secret_key=key)["error"]["code"] == "PAYMENT_PROVIDER_TEST_KEY"
    assert connect(h, saved["revision"], secret_key=LIVE_KEY)["record"]["live"]


def test_a_card_payment_is_in_the_audit_log_without_its_amount(h, provider):
    owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page)
    notify(h, page)
    notify(h, page)
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "organisation.payment.record")).one()
        assert (event.actor_id, event.reason, event.detail) == (
            h.seed["identities"]["billing"], "Paid online with Moyasar", {"provider": "moyasar"})


def test_a_key_that_can_no_longer_be_read_is_said_so(h, provider, monkeypatch):
    owing(h)
    connect(h)
    monkeypatch.setenv("ROTA_DATA_KEY", "18" * 32)
    object.__setattr__(h.settings, DATA_KEY_ATTR, "18" * 32)
    assert account(h)["checkout_status"] == "unavailable"
    assert open_page(h, 409)["error"]["code"] == "PAYMENT_PROVIDER_KEY"


def test_the_next_pass_starts_after_the_organisation_asked_about_last(tenants, monkeypatch):  # noqa: F811
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        db.add(m.InvoiceSettings(**SELLER))
        both = sorted(db.scalars(select(m.Organisation.id)))
    asked, clock = [], [0.0]

    def slow(_engine, organisation_id, _settings, until):
        asked.append(organisation_id)
        clock[0] += worker.PAYMENT_LOOKUP_SECONDS + 1

    monkeypatch.setattr(checkouts, "sync", slow)
    monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
    for _ in range(3):
        run_worker(h)
    assert len(both) == 2 and asked == [both[0], both[1], both[0]]


def test_the_worker_stops_asking_when_its_time_is_up(h, provider, monkeypatch):
    owing(h)
    connect(h)
    open_page(h)
    provider.pay(*provider.pages.values())
    asked = len(provider.asked)
    monkeypatch.setattr(worker, "PAYMENT_LOOKUP_SECONDS", -1)
    run_worker(h)
    assert len(provider.asked) == asked


def test_new_settings_open_their_own_page_and_restored_settings_find_late_payment(h, provider):
    owed = owing(h)
    saved = connect(h)["record"]
    first = open_page(h)["url"]
    original, = provider.pages.values()
    changed = connect(h, saved["revision"], secret_key=OTHER_KEY)["record"]
    assert changed["key_hint"] == saved["key_hint"]
    provider.key = OTHER_KEY
    assert account(h)["checkout_open"]
    second = open_page(h)["url"]
    assert first != second and open_page(h)["url"] == second
    assert len(provider.pages) == 2
    replacement = {**original, "callback_url": original["callback_url"] + "x", "payments": []}
    provider.pages[original["id"]] = replacement
    provider.pay(replacement)
    replacement["payments"][0]["callback_url"] = original["callback_url"]
    assert notify(h, original).status_code == 502
    assert account(h)["balance_minor"] == owed
    assert open_page(h, 502)["error"]["code"] == "PAYMENT_PAGE_UNCONFIRMED"
    assert len(provider.pages) == 2
    connect(h, changed["revision"], secret_key=KEY)
    provider.key = KEY
    provider.pages[original["id"]] = original
    provider.pay(original)
    notice = {"callback_url": original.pop("callback_url")}
    assert [notify(h, notice).status_code for _ in range(2)] == [204, 204]
    seen = account(h)
    assert seen["balance_minor"] == 0 and len(seen["payments"]) == 1


@pytest.mark.parametrize("omit_callback", [False, True])
def test_legacy_page_is_reconciled_but_only_a_new_page_is_handed_out(h, provider, omit_callback):
    owed = owing(h)
    connect(h)
    first = open_page(h)["url"]
    original, = provider.pages.values()
    legacy = "v1" + "s" * 41  # a previous, unversioned 43-character token
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout)).token = legacy
    original["callback_url"] = original["callback_url"].rsplit("/", 1)[0] + "/" + legacy
    assert open_page(h)["url"] != first
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout).where(m.BillingCheckout.token == legacy)).expires_at = m.now() - timedelta(days=1)
    notice = {"callback_url": original["callback_url"]}
    if omit_callback:
        del original["callback_url"]
    provider.pay(original)
    url = original["url"]
    original["url"] = url + "-other"
    assert notify(h, notice).status_code == 502 and account(h)["balance_minor"] == owed
    original["url"] = url
    assert notify(h, notice).status_code == 204 and account(h)["balance_minor"] == 0
    assert notify(h, notice).status_code == 204 and len(account(h)["payments"]) == 1


@pytest.mark.parametrize("change,code", [
    ("replace", "CHECKOUT_CHANGED"), ("disable", "PAYMENT_PROVIDER_OFF"), ("partial", "CHECKOUT_CHANGED"),
    ("settle", "NOTHING_TO_PAY"), ("sign_out", "SESSION_EXPIRED"),
])
def test_account_changes_while_the_provider_opens_a_page(h, provider, change, code):
    owed = owing(h)
    saved = connect(h)["record"]

    def update():
        if change == "replace":
            connect(h, saved["revision"], secret_key=OTHER_KEY)
            provider.key = OTHER_KEY
        elif change == "disable":
            connect(h, saved["revision"], enabled=False, secret_key=None)
        elif change == "sign_out":
            with transaction(h.app.state.engine, write=True) as db:
                db.scalar(select(m.Session).where(m.Session.identity_id == h.seed["identities"]["billing"])).revoked = True
        else:
            pay(h, owed if change == "settle" else 1)

    provider.during_open = update
    assert open_page(h, 401 if change == "sign_out" else 409)["error"]["code"] == code
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.BillingCheckout)) is None
    if change in {"partial", "replace"}:
        new = open_page(h)["url"]
        fresh = list(provider.pages.values())[-1]
        assert new == fresh["url"] and fresh["amount"] == (owed - 1 if change == "partial" else owed)
        assert fresh["currency"] == "SAR" and open_page(h)["url"] == new


@pytest.mark.parametrize("notice", [True, False])
def test_a_payment_can_settle_the_account_while_a_new_page_opens(h, provider, notice):
    owing(h)
    connect(h)
    open_page(h)
    first, = provider.pages.values()
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout)).expires_at = m.now() + timedelta(minutes=5)

    def settle():
        provider.pay(first)
        if notice:
            notify(h, first).raise_for_status()

    provider.during_open = settle
    assert open_page(h, 409)["error"]["code"] == "NOTHING_TO_PAY"
    assert notify(h, first).status_code == 204
    seen = account(h)
    assert seen["balance_minor"] == 0 and not seen["checkout_open"] and len(seen["payments"]) == 1
    with transaction(h.app.state.engine) as db:
        assert list(db.scalars(select(m.BillingCheckout.reference))) == [first["id"]]


def test_expired_page_needs_a_fresh_answer_even_after_automatic_lookups_end(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    age_page(h)
    seen = account(h)
    assert not seen["checkout_open"] and seen["checkout_status"] == "refresh_required"
    page["status"] = "expired"
    assert_refresh(h, 0, "available", owed, "test")
    assert account(h)["checkout_status"] == "available"
    assert [method for method, _ in provider.asked] == ["POST", "GET"]


def test_live_payment_cannot_be_confirmed_by_a_test_key(h, provider):
    owed = owing(h)
    saved = connect(h, secret_key=LIVE_KEY)["record"]
    provider.key = LIVE_KEY
    open_page(h)
    connect(h, saved["revision"])
    provider.key = KEY
    seen = account(h)
    assert not seen["checkout_open"] and seen["checkout_status"] == "reconciliation_required"
    assert_refresh(h, 0, "reconciliation_required", owed)
    assert_payment_held(h, provider)
    assert len(provider.asked) == 1


def test_hold_precedes_credit_and_a_verified_decline_clears_it(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page, "authorized")
    assert_refresh(h, 0, "reconciliation_required", owed)
    pay(h, owed + 1)
    assert account(h)["checkout_status"] == "reconciliation_required"
    assert_refresh(h, 0, "reconciliation_required", -1)
    assert_payment_held(h, provider)
    page["payments"][0]["status"] = "failed"
    assert_refresh(h, 0, "settled", -1)


@pytest.mark.parametrize("change", ["replace", "disable", "partial", "sign_out"])
@pytest.mark.parametrize("direct", [True, False])
def test_refresh_rechecks_the_account_and_session_after_lookup(h, provider, change, direct):
    owed = owing(h)
    saved = connect(h)["record"]
    open_page(h)

    def update():
        if change == "replace":
            connect(h, saved["revision"], secret_key=OTHER_KEY)
        elif change == "disable":
            connect(h, saved["revision"], enabled=False, secret_key=None)
        elif change == "partial":
            pay(h, 1)
        else:
            with transaction(h.app.state.engine, write=True) as db:
                db.scalar(select(m.Session).where(m.Session.identity_id == h.seed["identities"]["billing"])).revoked = True

    provider.during_lookup = update
    if direct:
        error = open_page(h, 401 if change == "sign_out" else 409)["error"]
        assert error["code"] == {"disable": "PAYMENT_PROVIDER_OFF", "sign_out": "SESSION_EXPIRED"}.get(
            change, "CHECKOUT_RECONCILIATION")
    elif change == "sign_out":
        reply = h.client("billing").post("/api/billing/checkout/refresh")
        assert reply.status_code == 401 and reply.json()["error"]["code"] == "SESSION_EXPIRED"
    else:
        assert_refresh(h, 0, "reconciliation_required" if change == "disable" else "refresh_required", owed - int(change == "partial"))
    assert [method for method, _ in provider.asked] == ["POST", "GET"]


def age_page(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout)).expires_at = m.now() - checkouts.LATE - timedelta(days=1)


@pytest.mark.parametrize("partial", [False, True])
def test_direct_checkout_reconciles_missed_payments_before_issuing_a_page(h, provider, partial):
    owed = owing(h)
    connect(h)
    open_page(h)
    old, = provider.pages.values()
    age_page(h)
    provider.pay(old, "captured" if partial else "paid")
    if partial:
        old["payments"][0]["captured"] = 300
        old["status"] = "paid"
        url = open_page(h)["url"]
        _, new = provider.pages.values()
        assert new["amount"] == owed - 300 and new["url"] == url
    else:
        assert open_page(h, 409)["error"]["code"] == "NOTHING_TO_PAY"
        assert len(provider.pages) == 1
    assert [p["amount_minor"] for p in account(h)["payments"]] == [300 if partial else owed]
    assert [method for method, _ in provider.asked] == ["POST", "GET"] + (["POST"] if partial else [])


def test_platform_ledger_warns_after_partial_and_refund_without_requiring_a_key(h, provider, monkeypatch):
    owed = owing(h)
    connect(h)
    open_page(h)
    age_page(h)
    monkeypatch.setattr(checkouts, "_key", lambda *args: pytest.fail("manual ledger accessed provider key"))
    for seen, amount in ((h.get("operator", platform_path(h) + "/billing"), owed),
                         (pay(h, 100), owed - 100), (pay(h, -100, "refund"), owed)):
        assert not seen["checkout_open"] and seen["pay_online"] is None
        assert seen["checkout_status"] == "reconciliation_required"
        assert seen["balance_minor"] == amount and seen["balance_minor_exact"] == str(amount)
        assert sum(p["amount_minor"] for p in seen["payments"]) == owed - amount
    assert len(provider.asked) == 1


def test_delayed_notice_looks_up_only_its_page_even_behind_a_full_backlog(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    old, = provider.pages.values()
    age_page(h)
    provider.pay(old)
    assert checkouts.sync(h.app.state.engine, h.seed["organisation_id"], h.settings) == 0
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(checkouts.CHECKOUTS_PER_HOUR + 1):
            db.add(m.BillingCheckout(organisation_id=h.seed["organisation_id"], provider="moyasar", live=False,
                token=f"unrelated-{i}", reference=f"other-{i}", url="https://pay.example.test/other", amount_minor=owed,
                currency="SAR", expires_at=m.now(), opened_by=h.seed["identities"]["billing"]))
    assert_payment_held(h, provider)
    assert [notify(h, old).status_code for _ in range(2)] == [204, 204]
    assert [method for method, _ in provider.asked] == ["POST", "GET"]
    assert provider.asked[-1][1].endswith("/" + old["id"])
    seen = account(h)
    assert seen["balance_minor"] == 0 and [p["amount_minor"] for p in seen["payments"]] == [owed]
