"""Synthetic Moyasar deliveries. The API key and the delivery token are separate credentials."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import payment_webhooks as hooks
from apps.api.services.payment_providers import Moyasar, unavailable
from .api_command_cases import DATA_KEY_ATTR
from .test_billing_invoices import account
from .test_billing_online_payment import KEY, connect, open_page, owing, provider  # noqa: F401
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401

SECRET = 'synthetic-delivery-token'
PAYMENT = 'aabbccdd-0000-4000-8000-112233445566'
PAGE = '00000000-0000-4000-8000-000000000000'


def delivery(number=1, kind='paid', **changes):
    return {'id': f'11111111-0000-4000-8000-{number:012d}', 'type': f'payment_{kind}',
            'live': False, 'secret_token': SECRET, 'account_name': 'synthetic private name',
            'data': {'id': PAYMENT, 'invoice_id': PAGE, 'source': {'token': 'never store this'}}, **changes}


def evidence(body):
    return hooks._evidence(json.dumps(body).encode(), SECRET, False, PAGE)


def test_only_documented_identifiers_are_retained():
    assert evidence(delivery()) == dict(provider_event_id=delivery()['id'], event_type='payment_paid',
                                        payment_reference=PAYMENT, checkout_reference=PAGE)
    for token in (None, KEY, 'incorrect', 'é', ['wrong']):
        with pytest.raises(Problem) as failure:
            evidence(delivery(secret_token=token))
        assert failure.value.status == 401
    for changes in ({'live': True}, {'live': 0}, {'id': ''}, {'type': 'other'}, {'data': None},
                    {'data': {'id': PAYMENT}}, {'organisation_id': PAYMENT},
                    {'data': {**delivery()['data'], 'metadata': {'organisationId': PAYMENT}}}):
        with pytest.raises(Problem):
            evidence(delivery(**changes))
    with pytest.raises(Problem):
        hooks._evidence(b'{"id":1,"id":2}', SECRET, False, PAGE)


@pytest.mark.parametrize('bad', [None, 1, True, [], 'a' * 121, '../x', PAYMENT + '?secret', PAYMENT + '\n'])
def test_no_unsafe_reference_reaches_the_provider(bad, monkeypatch):
    adapter = Moyasar(KEY)
    monkeypatch.setattr(adapter, '_call', lambda *_: pytest.fail('unexpected provider request'))
    for key in ('id', 'invoice_id'):
        with pytest.raises(Problem):
            evidence(delivery(data={**delivery()['data'], key: bad}))
    for args in ((bad, PAGE), (PAYMENT, bad)):
        with pytest.raises(Problem):
            adapter.payment(*args)


def test_paid_and_partial_capture_have_different_refund_limits():
    page = SimpleNamespace(amount_minor=1000)
    paid = dict(amount=1000, captured=0, refunded=0, status='paid')
    assert hooks._amounts(paid, page) == (1000, 0)
    assert hooks._amounts(dict(paid, status='captured', captured=300), page) == (300, 0)
    assert hooks._amounts(dict(paid, status='refunded', captured=300, refunded=250), page) == (300, 250)
    for changes in ({'status': 'authorized'}, {'status': 'succeeded'}, {'amount': '1000'}, {'amount': 999},
                    {'status': 'captured', 'captured': True}, {'status': 'captured', 'captured': 1001}, {'refunded': 0.0},
                    {'status': 'captured'}, {'status': 'refunded'}, {'refunded': 1},
                    {'status': 'refunded', 'captured': 300, 'refunded': 301}):
        with pytest.raises(Problem):
            hooks._amounts({**paid, **changes}, page)


def send(h, body, tenant=None, **headers):
    client = TestClient(h.app, base_url=h.settings.public_origin)
    return client.post(f"/api/billing/webhooks/moyasar/{tenant or h.seed['organisation_id']}", json=body,
                       headers={'user-agent': 'private-header', 'x-trace-id': 'caller-trace', **headers})


@pytest.fixture
def checkout(h, provider):  # noqa: F811
    gross = owing(h)
    saved = connect(h, webhook_secret=SECRET)['record']
    assert SECRET not in repr(saved)
    open_page(h)
    page, = provider.pages.values()
    assert page['id'] == PAGE
    state = dict(id=PAYMENT, invoice_id=PAGE, amount=gross, status='paid', currency='SAR', captured=0, refunded=0)
    page['status'] = 'paid'
    page['payments'].append(state)
    provider.pages[PAYMENT] = state
    return SimpleNamespace(page=page, state=state, saved=saved, fake=provider, gross=gross)


def test_invalid_token_cannot_reserve_an_id_and_headers_never_authenticate(h, checkout):
    assert send(h, delivery(), origin='https://other.example.test').status_code == 403
    assert send(h, delivery(secret_token=KEY), **{'x-moyasar-token': SECRET}).status_code == 401
    assert send(h, delivery(live=True)).status_code == 400
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.PaymentWebhookEvent)) is None
        assert SECRET not in db.scalar(select(m.PaymentProviderSettings.webhook_secret_ciphertext))
    assert send(h, delivery()).headers['x-payment-webhook'] == 'accepted'
    assert send(h, delivery(account_name='redelivery')).headers['x-payment-webhook'] == 'duplicate'
    assert send(h, delivery(kind='refunded')).status_code == 409
    assert send(h, delivery(secret_token='wrong')).status_code == 401
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.PaymentWebhookEvent)).one()
        assert event.processing_status == 'applied'
        for value in (SECRET, 'synthetic private name', 'never store this', 'private-header', 'caller-trace'):
            assert value not in repr(vars(event))
        audit = db.scalars(select(m.AuditEvent).filter_by(correlation_id=event.id)).one()
        assert audit.request_id and audit.trace_id == audit.request_id != 'caller-trace'
        assert audit.ip_address and not audit.user_agent and audit.detail == {'provider': 'moyasar'}
        assert db.get(m.Identity, audit.actor_id).disabled and audit.organisation_id == event.organisation_id
    assert account(h)['balance_minor'] == 0


def test_no_webhooks_without_a_token_or_on_real_deployments(h, provider):  # noqa: F811
    saved = connect(h)['record']
    assert send(h, delivery()).status_code == 404
    connect(h, saved['revision'], webhook_secret=SECRET)
    object.__setattr__(h.settings, 'deployment', 'production')
    assert send(h, delivery()).status_code == 404
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.PaymentWebhookEvent)) is None


def test_initial_and_retry_lookup_see_committed_evidence_without_a_writer(h, checkout, monkeypatch):
    engine = h.app.state.engine
    lookup, calls = Moyasar.payment, []

    def reconcile(adapter, payment, invoice):
        # A distinct writer must be able to lock the evidence during either lookup.
        with transaction(engine, write=True) as db:
            event = db.scalars(select(m.PaymentWebhookEvent).with_for_update()).one()
            calls.append((event.processing_status, event.processing_error))
        if len(calls) == 1:
            raise unavailable()
        return lookup(adapter, payment, invoice)

    monkeypatch.setattr(Moyasar, 'payment', reconcile)
    assert send(h, delivery()).status_code == 503
    assert send(h, delivery()).headers['x-payment-webhook'] == 'accepted'
    assert send(h, delivery()).headers['x-payment-webhook'] == 'duplicate'
    assert calls == [('received', None), ('failed', 'PAYMENT_PROVIDER_UNAVAILABLE')]
    assert len(account(h)['payments']) == 1


def test_provider_changes_and_late_audit_failure_leave_no_partial_payment(h, checkout, monkeypatch):
    lookup = Moyasar.payment

    def rotate(adapter, payment, invoice):
        state = lookup(adapter, payment, invoice)
        connect(h, checkout.saved['revision'], secret_key='sk_test_rotated_key')
        return state

    with monkeypatch.context() as patch:
        patch.setattr(Moyasar, 'payment', rotate)
        assert send(h, delivery()).status_code == 503
    assert account(h)['payments'] == []
    checkout.fake.key = 'sk_test_rotated_key'

    def failed_audit(*args, **kwargs):
        raise Problem(409, 'PAYMENT_AUDIT', 'Synthetic refusal')

    with monkeypatch.context() as patch:
        patch.setattr(hooks, 'record_event', failed_audit)
        assert send(h, delivery()).status_code == 503
    assert account(h)['payments'] == []
    assert send(h, delivery()).status_code == 204
    assert len(account(h)['payments']) == 1


def test_authorization_missing_or_conflicting_evidence_never_credits_money(h, checkout):
    state = checkout.state.copy()
    for changes in ({'status': 'authorized'}, {'status': 'succeeded'}, {'id': PAGE}, {'invoice_id': PAYMENT},
                    {'currency': 'USD'}, {'live': True}, {'metadata': {'organisation_id': PAGE}}):
        checkout.state.update({**state, **changes})
        assert send(h, delivery()).status_code == 503
        checkout.state.clear()
    checkout.state.update(state)
    checkout.page['callback_url'] += 'changed'
    assert send(h, delivery()).status_code == 503
    assert account(h)['payments'] == []


def test_refunds_wait_for_capture_use_deltas_and_cannot_exceed_recorded_money(h, checkout):
    with transaction(h.app.state.engine, write=True) as db:
        db.scalars(select(m.BillingCheckout)).one().amount_minor = 500
    checkout.page['amount'] = 500
    state = checkout.state
    state.update(amount=500, status='refunded', captured=300, refunded=100)
    assert send(h, delivery(2, 'refunded')).status_code == 503
    state.update(status='captured', refunded=0)
    assert send(h, delivery(1, 'captured')).status_code == 204
    assert send(h, delivery(1, 'captured')).headers['x-payment-webhook'] == 'duplicate'
    assert send(h, delivery(6, 'captured')).status_code == 204
    # Even a provider claiming a full sale cannot reverse 400 against the 300 actually booked.
    state.update(status='refunded', captured=0, refunded=400)
    assert send(h, delivery(2, 'refunded')).status_code == 503
    assert [p['amount_minor'] for p in account(h)['payments']] == [300]
    for number, value in ((2, 100), (3, 100), (4, 300), (4, 300), (5, 200)):
        state.update(captured=300, refunded=value)
        assert send(h, delivery(number, 'refunded')).status_code == 204
    with transaction(h.app.state.engine) as db:
        payments = db.scalars(select(m.BillingPayment).order_by(m.BillingPayment.amount_minor)).all()
        assert [(p.reference, p.amount_minor) for p in payments] == [
            (f'{PAYMENT}:refund:300', -200), (f'{PAYMENT}:refund:100', -100), (PAYMENT, 300)]
        audits = db.scalars(select(m.AuditEvent).filter_by(action='organisation.payment.record')).all()
        assert sorted(a.reason for a in audits) == ['Online payment', 'Online refund', 'Online refund']


def test_refund_sum_matches_only_the_exact_tenant_source_and_payment(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    tenant = h.seed['organisation_id']
    with transaction(owner, write=True) as db:
        for organisation, source, reference, amount in (
                (tenant, hooks.REFUND, PAYMENT, -100),
                (tenant, hooks.REFUND, PAYMENT.upper(), -200),
                (tenant, hooks.REFUND, PAYMENT + '-other', -300),
                (tenant, 'recorded', PAYMENT, -400),
                (other['organisation_id'], hooks.REFUND, PAYMENT, -500)):
            db.add(m.BillingPayment(organisation_id=organisation, source=source, reference=f'{reference}:refund:{-amount}',
                                    received_on=m.now().date(), amount_minor=amount))
        db.flush()
        assert hooks._refunded_total(db, tenant, PAYMENT) == 100
        assert hooks._refunded_total(db, other['organisation_id'], PAYMENT) == 500


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_racing_duplicates_and_distinct_refunds_are_serialized(h, checkout, monkeypatch):
    barrier, lookup = Barrier(2), Moyasar.payment

    def simultaneous(adapter, payment, invoice):
        state, page = lookup(adapter, payment, invoice)
        index = barrier.wait(timeout=10)
        if state['status'] == 'refunded':
            state['refunded'] = (300, 700)[index]
        return state, page

    def apply(body):
        return hooks.receive(h.app.state.engine, h.seed['organisation_id'], json.dumps(body).encode(), h.settings)

    monkeypatch.setattr(Moyasar, 'payment', simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(apply, [delivery(), delivery()])) == ['accepted', 'duplicate']
        checkout.state.update(status='refunded', refunded=300)
        assert list(pool.map(apply, [delivery(2, 'refunded'), delivery(3, 'refunded')])) == ['accepted', 'accepted']
    with transaction(h.app.state.engine) as db:
        amounts = db.scalars(select(m.BillingPayment.amount_minor)).all()
        assert amounts.count(checkout.gross) == 1 and sum(amounts) == checkout.gross - 700
        assert len(db.scalars(select(m.PaymentWebhookEvent)).all()) == 3


def test_misrouted_webhook_cannot_credit_another_organisation(tenants, monkeypatch):  # noqa: F811
    h, owner, other, _ = tenants
    object.__setattr__(h.settings, DATA_KEY_ATTR, '17' * 32)
    monkeypatch.setenv('ROTA_DATA_KEY', '17' * 32)
    connect(h, webhook_secret=SECRET)
    state = dict(id=PAYMENT, invoice_id=PAGE, amount=1000, status='paid', currency='SAR', captured=0, refunded=0)
    monkeypatch.setattr(Moyasar, 'payment', lambda *_: (state, {}))
    assert send(h, delivery(), other['organisation_id']).status_code == 503
    with transaction(owner) as db:
        assert db.scalar(select(m.PaymentWebhookEvent.processing_error)) == 'PAYMENT_CHECKOUT'
        assert db.scalar(select(m.BillingPayment)) is None
