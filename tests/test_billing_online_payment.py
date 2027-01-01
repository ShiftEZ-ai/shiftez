"""Paying online: the provider's answer is the only proof of a payment, and it counts once."""
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import checkouts, invoices, payment_providers, payment_webhooks
from apps.api.services.payment_providers import AuthoritativeStatus
from apps.worker import main as worker

from .api_command_cases import DATA_KEY_ATTR
from .test_billing_invoices import REASON, account, run_worker, set_up
from .test_billing_plans import SELLER, choose, save_plan
from .test_organisation_isolation import tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

KEY = "sk_test_synthetic_key"
LIVE_KEY = "sk_live_synthetic_key"


class FakeMoyasar:
    """The two documented calls, answered from memory."""

    def __init__(self):
        self.pages, self.asked, self.down, self.key = {}, [], False, KEY

    def request(self, method, url, *, json=None, auth=None, timeout, follow_redirects):
        assert auth == (self.key, "") and timeout and not follow_redirects
        self.asked.append((method, url))
        if self.down:
            raise httpx.ConnectError("synthetic outage")
        if method == "POST":
            page = {"id": f"00000000-0000-4000-8000-{len(self.pages):012d}", "status": "initiated", "payments": [], **json}
            page["url"] = "https://pay.example.test/" + page["id"]
            self.pages[page["id"]] = page
            return httpx.Response(201, json=page)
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


def notify(h, page, **body):
    """As the provider sends it: with no session and no origin."""
    path = page["callback_url"].removeprefix(h.settings.public_origin)
    return TestClient(h.app, base_url=h.settings.public_origin).post(path, json=body)


def test_a_balance_is_paid_on_the_providers_page_and_recorded_once(h, provider):
    owed = owing(h)
    assert account(h)["pay_online"] is None
    connect(h)
    assert account(h)["pay_online"] == "test"
    url = open_page(h)["url"]
    page, = provider.pages.values()
    assert url == page["url"] and (page["amount"], page["currency"]) == (owed, "SAR")
    assert open_page(h)["url"] == url and len(provider.pages) == 1, "a second press opens the same page"
    assert account(h)["checkout_open"]
    provider.pay(page)
    assert [notify(h, page).status_code for _ in range(3)] == [204, 204, 204]
    seen = account(h)
    assert seen["balance_minor"] == 0 and len(seen["payments"]) == 1 and not seen["checkout_open"]
    assert seen["invoices"][0]["status"] == "paid"
    assert open_page(h, 409)["error"]["code"] == "NOTHING_TO_PAY"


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
    reply = h.client("billing").post("/api/billing/checkout/refresh")
    assert reply.json() == {"received": 1} and account(h)["balance_minor"] == 0
    assert h.client("billing").post("/api/billing/checkout/refresh").json() == {"received": 0}


def test_a_page_of_the_test_key_is_not_offered_or_asked_about_with_the_live_one(h, provider):
    owing(h)
    saved = connect(h)
    old = open_page(h)["url"]
    connect(h, saved["record"]["revision"], secret_key=LIVE_KEY)
    provider.key, provider.pages = LIVE_KEY, {}
    assert account(h)["pay_online"] == "live" and not account(h)["checkout_open"]
    provider.pages["taken"] = {}  # so the next page gets an id of its own
    assert open_page(h)["url"] != old
    page = list(provider.pages.values())[-1]
    provider.pay(page)
    assert notify(h, page).status_code == 204 and account(h)["balance_minor"] == 0


def test_a_page_without_an_answer_keeps_no_other_from_being_asked_about(h, provider):
    owed = owing(h)
    connect(h)
    open_page(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.BillingCheckout)).amount_minor -= 1  # a page for what was owed before
    open_page(h)
    lost, page = provider.pages.values()
    del provider.pages[lost["id"]]
    provider.pay(page)
    assert h.client("billing").post("/api/billing/checkout/refresh").status_code == 409
    assert account(h)["balance_minor"] == 0 and account(h)["payments"][0]["amount_minor"] == owed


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


def test_a_test_key_settles_nothing_on_a_real_deployment(h, provider):
    owed = owing(h)
    saved = connect(h)["record"]
    open_page(h)
    page, = provider.pages.values()
    provider.pay(page)
    object.__setattr__(h.settings, "deployment", "production")
    assert h.get("operator", "/api/billing/settings")["test_keys"] is False
    assert notify(h, page).status_code == 204 and account(h)["balance_minor"] == owed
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
    assert open_page(h, 409)["error"]["code"] == "PAYMENT_PROVIDER_KEY"


def webhook(h, organisation_id, payload, secret='synthetic-webhook-secret', **headers):
    raw = json.dumps(payload, separators=(',', ':')).encode()
    signature = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    request = TestClient(h.app, base_url=h.settings.public_origin)
    return request.post(f'/api/billing/webhooks/moyasar/{organisation_id}', content=raw,
                        headers={'x-moyasar-signature': signature, **headers})


def test_unconfigured_webhook_authenticates_before_feature_off_response(h):
    payload = {'id': 'event-feature-off', 'type': 'payment_paid'}
    raw = json.dumps(payload, separators=(',', ':')).encode()
    response = TestClient(h.app, base_url=h.settings.public_origin).post(
        f"/api/billing/webhooks/moyasar/{h.seed['organisation_id']}",
        content=raw, headers={'origin': h.settings.public_origin})
    assert response.status_code == 401 and response.json()['error']['code'] == 'AUTH_REQUIRED'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_signed_webhook_is_durable_and_duplicate_safe(h, provider, monkeypatch):
    owed = owing(h)
    connect(h, webhook_secret='synthetic-webhook-secret')
    monkeypatch.setattr(payment_providers.Moyasar, 'authoritative_status',
                        lambda _self, _payload: AuthoritativeStatus(
                            'payment-evt-1', 'paid', owed, 'SAR', organisation_id=h.seed['organisation_id']))
    payload = {'id': 'event-evt-1', 'type': 'payment_paid', 'data': {'id': 'payment-evt-1'}}
    cross_origin = webhook(h, h.seed['organisation_id'], payload, origin='https://other.example.test')
    assert cross_origin.status_code == 403 and cross_origin.json()['error']['code'] == 'ORIGIN_REJECTED'
    first = webhook(h, h.seed['organisation_id'], payload)
    assert first.status_code == 204 and first.headers['x-payment-webhook'] == 'accepted'
    assert webhook(h, h.seed['organisation_id'], payload).headers['x-payment-webhook'] == 'duplicate'
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.PaymentWebhookEvent)).one()
        assert event.signature_result == 'valid' and event.processing_status == 'applied'
        assert event.payload_hash == hashlib.sha256(json.dumps(payload, separators=(',', ':')).encode()).hexdigest()
    assert account(h)['balance_minor'] == 0


def test_invalid_webhook_signature_is_rejected_and_recorded(h, provider):
    owing(h)
    connect(h, webhook_secret='synthetic-webhook-secret')
    payload = {'id': 'event-bad', 'type': 'payment_paid', 'data': {'id': 'payment-bad'}}
    response = webhook(h, h.seed['organisation_id'], payload, secret='wrong-webhook-secret')
    assert response.status_code == 401 and response.json()['error']['code'] == 'PAYMENT_WEBHOOK_SIGNATURE'
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.PaymentWebhookEvent)).one()
        assert event.signature_result == 'invalid' and event.processing_status == 'rejected'


def test_failed_webhook_retries_and_succeeded_delivery_stays_idempotent(h, provider, monkeypatch):
    owed = owing(h)
    connect(h, webhook_secret='synthetic-webhook-secret')
    organisation_id = h.seed['organisation_id']
    state = AuthoritativeStatus('payment-retry', 'paid', owed, 'SAR', organisation_id=organisation_id)
    calls = []

    def reconcile(_self, _payload):
        calls.append(1)
        if len(calls) == 1:
            raise payment_providers.unavailable()
        return state

    monkeypatch.setattr(payment_providers.Moyasar, 'authoritative_status', reconcile)
    payload = {'id': 'event-retry', 'type': 'payment_paid', 'data': {'id': 'payment-retry'}}
    first = webhook(h, organisation_id, payload)
    assert first.status_code == 503 and first.headers['x-payment-webhook'] == 'retry'
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.PaymentWebhookEvent))
        assert event.processing_status == 'failed' and event.processing_error == 'PAYMENT_PROVIDER_UNAVAILABLE'
    assert webhook(h, organisation_id, payload).headers['x-payment-webhook'] == 'duplicate'
    assert webhook(h, organisation_id, payload).headers['x-payment-webhook'] == 'duplicate'
    assert len(calls) == 2 and len(account(h)['payments']) == 1 and account(h)['balance_minor'] == 0


def test_unconfigured_webhook_recovers_after_secret_is_saved(h, provider, monkeypatch):
    owed = owing(h)
    saved = connect(h)
    organisation_id = h.seed['organisation_id']
    monkeypatch.setattr(payment_providers.Moyasar, 'authoritative_status',
                        lambda _self, _payload: AuthoritativeStatus(
                            'payment-secret-retry', 'paid', owed, 'SAR', organisation_id=organisation_id))
    payload = {'id': 'event-secret-retry', 'type': 'payment_paid', 'data': {'id': 'payment-secret-retry'}}
    assert webhook(h, organisation_id, payload).status_code == 503
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.PaymentWebhookEvent))
        assert event.signature_result == 'unconfigured' and event.processing_status == 'rejected'
    connect(h, saved['record']['revision'], webhook_secret='synthetic-webhook-secret')
    assert webhook(h, organisation_id, payload).headers['x-payment-webhook'] == 'duplicate'
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.PaymentWebhookEvent))
        assert event.signature_result == 'valid' and event.processing_status == 'applied'
    assert account(h)['balance_minor'] == 0 and len(account(h)['payments']) == 1


def test_moyasar_payment_response_keeps_gross_and_cumulative_refund_amount(monkeypatch):
    adapter = payment_providers.Moyasar(KEY)
    monkeypatch.setattr(adapter, '_call', lambda _method, _path: {
        'id': 'payment-23097', 'status': 'refunded', 'amount': 23097,
        'refunded': 300, 'currency': 'SAR', 'invoice_id': 'invoice-1',
    })
    state = adapter.authoritative_status({'data': {'id': 'payment-23097'}})
    assert (state.reference, state.amount_minor, state.refunded_minor, state.checkout_reference) == (
        'payment-23097', 23097, 300, 'invoice-1')


def test_webhook_partial_refunds_use_cumulative_delta_and_stable_id(h, provider, monkeypatch):
    owing(h)
    connect(h, webhook_secret='synthetic-webhook-secret')
    organisation_id = h.seed['organisation_id']
    gross = 23097
    refund_300 = AuthoritativeStatus('payment-evt-2', 'refunded', gross, 'SAR', organisation_id=organisation_id,
                                     refunded_minor=300)
    capture = AuthoritativeStatus('payment-evt-2', 'paid', gross, 'SAR', organisation_id=organisation_id)
    refund_700 = AuthoritativeStatus('payment-evt-2', 'refunded', gross, 'SAR', organisation_id=organisation_id,
                                     refunded_minor=700)
    states = iter((refund_300, capture, refund_300, refund_300, refund_700, refund_700))
    monkeypatch.setattr(payment_providers.Moyasar, 'authoritative_status', lambda _self, _payload: next(states))
    refund_300_payload = {'id': 'event-refund-evt-2-300', 'type': 'payment_refunded',
                          'data': {'id': 'payment-evt-2'}}
    capture_payload = {'id': 'event-capture-evt-2', 'type': 'payment_captured', 'data': {'id': 'payment-evt-2'}}
    refund_700_payload = {'id': 'event-refund-evt-2-700', 'type': 'payment_refunded',
                          'data': {'id': 'payment-evt-2'}}
    assert webhook(h, organisation_id, refund_300_payload).status_code == 503
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.PaymentWebhookEvent).where(
            m.PaymentWebhookEvent.provider_event_id == 'event-refund-evt-2-300'))
        assert event.processing_status == 'failed' and event.processing_error == 'PAYMENT_REFUND_ORDER'
        assert db.scalars(select(m.BillingPayment)).all() == []
    assert webhook(h, organisation_id, capture_payload).status_code == 204
    assert webhook(h, organisation_id, refund_300_payload).headers['x-payment-webhook'] == 'duplicate'
    assert webhook(h, organisation_id, {
        **refund_300_payload, 'id': 'event-refund-evt-2-300-repeat'}
    ).headers['x-payment-webhook'] == 'accepted'
    assert webhook(h, organisation_id, refund_700_payload).headers['x-payment-webhook'] == 'accepted'
    assert webhook(h, organisation_id, {
        **refund_700_payload, 'id': 'event-refund-evt-2-700-repeat'}
    ).headers['x-payment-webhook'] == 'accepted'
    with transaction(h.app.state.engine) as db:
        payments = db.scalars(select(m.BillingPayment).order_by(m.BillingPayment.amount_minor)).all()
        assert [(payment.source, payment.reference, payment.amount_minor) for payment in payments] == [
            ('moyasar_refund', 'payment-evt-2:refund:700', -400),
            ('moyasar_refund', 'payment-evt-2:refund:300', -300),
            ('moyasar', 'payment-evt-2', gross)]


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_concurrent_cumulative_refunds_lock_before_delta(h, monkeypatch):
    owing(h)
    organisation_id = h.seed['organisation_id']
    reference = 'payment-concurrent-refund'
    gross = 23097
    with transaction(h.app.state.engine, write=True) as db:
        invoices.add_payment(db, organisation_id, 'moyasar', reference, gross, m.now().date())

    refund_300 = AuthoritativeStatus(reference, 'refunded', gross, 'SAR', organisation_id=organisation_id,
                                     refunded_minor=300)
    refund_700 = AuthoritativeStatus(reference, 'refunded', gross, 'SAR', organisation_id=organisation_id,
                                     refunded_minor=700)
    original_total = payment_webhooks._refunded_total
    first_read, second_read, release = Event(), Event(), Event()
    calls, calls_lock = 0, Lock()

    def delayed_total(db, tenant, payment_reference):
        nonlocal calls
        total = original_total(db, tenant, payment_reference)
        with calls_lock:
            calls += 1
            ordinal = calls
        if ordinal == 1:
            first_read.set()
            assert release.wait(10)
        else:
            second_read.set()
        return total

    monkeypatch.setattr(payment_webhooks, '_refunded_total', delayed_total)

    def apply(state, started):
        started.set()
        with transaction(h.app.state.engine, write=True, serialize=False) as db:
            return payment_webhooks._apply_payment(db, organisation_id, state, None)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(apply, refund_300, Event())
        assert first_read.wait(10)
        second_started = Event()
        second = pool.submit(apply, refund_700, second_started)
        assert second_started.wait(10)
        second_read.wait(1)  # It is set on the base implementation before the captured-row lock.
        release.set()
        assert first.result(timeout=10) is True
        assert second.result(timeout=10) is True

    with transaction(h.app.state.engine) as db:
        refunds = db.scalars(select(m.BillingPayment).where(
            m.BillingPayment.organisation_id == organisation_id,
            m.BillingPayment.source == 'moyasar_refund').order_by(m.BillingPayment.amount_minor)).all()
        assert [(refund.reference, refund.amount_minor) for refund in refunds] == [
            (f'{reference}:refund:700', -400), (f'{reference}:refund:300', -300)]


def test_webhook_event_cannot_cross_organisation_boundary(tenants, monkeypatch):  # noqa: F811
    h, owner, other, _ = tenants
    object.__setattr__(h.settings, DATA_KEY_ATTR, '17' * 32)
    monkeypatch.setenv('ROTA_DATA_KEY', '17' * 32)
    connect(h, webhook_secret='synthetic-webhook-secret')
    monkeypatch.setattr(payment_providers.Moyasar, 'authoritative_status',
                        lambda _self, _payload: AuthoritativeStatus(
                            'payment-cross', 'paid', 1, 'SAR', organisation_id=h.seed['organisation_id']))
    payload = {'id': 'event-cross', 'type': 'payment_paid', 'organisation_id': other['organisation_id'],
               'data': {'id': 'payment-cross'}}
    response = webhook(h, other['organisation_id'], payload)
    assert response.status_code == 503
    with transaction(owner) as db:
        event = db.scalar(select(m.PaymentWebhookEvent).where(
            m.PaymentWebhookEvent.organisation_id == other['organisation_id']))
        assert event is not None and event.processing_status == 'failed'
        assert db.scalar(select(m.BillingPayment).where(
            m.BillingPayment.organisation_id == other['organisation_id'])) is None


def test_the_next_pass_starts_after_the_organisation_asked_about_last(tenants, monkeypatch):  # noqa: F811
    h, owner, _other, _ = tenants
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
