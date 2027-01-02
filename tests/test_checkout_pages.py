"""Hosted checkout decisions with a fixed account and synthetic invoice responses."""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apps.api import models as m
from apps.api import schema
from apps.api.auth import Actor
from apps.api.errors import Problem
from apps.api.services import checkouts, payment_providers as providers
from apps.api.settings import Settings
from .api_command_cases import DATA_KEY_ATTR
from .clock_support import freeze_clock

REFERENCE = "00000000-0000-4000-8000-000000000001"
URL = "https://pay.example.test/invoice"
PATH = "/api/billing/notices/organisation/synthetic"
KEY = "sk_test_synthetic_same"
OTHER = "sk_test_other_same"


@pytest.fixture
def checkout(monkeypatch):
    freeze_clock(monkeypatch)
    settings = Settings(environment="test", **{DATA_KEY_ATTR: "17" * 32})
    actor = Actor("id", "department", "organisation", "Synthetic", frozenset({"billing"}), None, "session")
    row = m.PaymentProviderSettings(id="settings", revision=1, enabled=True, provider="moyasar", live=False,
                                    key_hint=KEY[-4:], secret_ciphertext=checkouts.encrypt_secret(
                                        KEY, checkouts.SECRET_CONTEXT, settings))
    account = SimpleNamespace(owed=500, pages=[], row=row)
    db = Mock()
    monkeypatch.setattr(schema, "supported_revision", lambda: "current")
    db.scalars.return_value = ["current"]
    monkeypatch.setattr(checkouts, "transaction", lambda engine: nullcontext(db))
    db.get.return_value = SimpleNamespace(name="Synthetic")
    db.scalar.return_value = "SAR"
    db.add.side_effect = account.pages.append
    monkeypatch.setattr(checkouts, "_subscription", lambda *args, **kwargs: object())
    monkeypatch.setattr(checkouts, "_provider", lambda *args, **kwargs: row)
    monkeypatch.setattr(checkouts, "_settings", lambda db: SimpleNamespace(name="Synthetic"))
    monkeypatch.setattr(checkouts, "balance", lambda *args: account.owed)
    monkeypatch.setattr(checkouts, "open_checkouts", lambda *args: account.pages)
    return db, actor, settings, account


@pytest.mark.parametrize("phase", ["prepare", "reuse", "keep"])
def test_a_schema_change_refuses_the_page_even_if_reusable(checkout, phase):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    page = providers.Page(REFERENCE, URL)
    if phase == "reuse":
        checkouts.keep(db, actor, prepared, page, settings)
    db.scalars.return_value = []
    with pytest.raises(Problem) as error:
        if phase == "keep":
            checkouts.keep(db, actor, prepared, page, settings)
        else:
            checkouts.prepare(db, actor, settings)
    assert error.value.code == "MIGRATION_REQUIRED"
    assert len(account.pages) == (1 if phase == "reuse" else 0)


def test_schema_change_after_preparation_stops_the_provider_call(checkout, monkeypatch):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    provider = Mock()
    monkeypatch.setitem(checkouts.PROVIDERS, account.row.provider, provider)
    db.scalars.return_value = []
    with pytest.raises(Problem) as error:
        checkouts.open_page(None, prepared)
    assert error.value.code == "MIGRATION_REQUIRED"
    provider.assert_not_called()


@pytest.fixture
def lookup(checkout, monkeypatch):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    checkouts.keep(db, actor, prepared, providers.Page(REFERENCE, URL), settings)
    db.scalar.reset_mock()
    first, = account.pages
    first.id, first.closed = "first", False
    account.pages.append(SimpleNamespace(id="second", reference="second", url=URL, amount_minor=500,
                                         currency="SAR", token="other", closed=False))
    account.active = False

    @contextmanager
    def transaction(engine):
        assert not account.active
        account.active = True
        try:
            yield db
        finally:
            account.active = False

    def write(engine, record):
        with transaction(engine) as session:
            result = record(session)
        account.after_write()
        return result

    db.get.side_effect = lambda model, key: (SimpleNamespace(timezone="UTC") if model is m.Organisation
                                             else next(page for page in account.pages if page.id == key))
    monkeypatch.setattr(checkouts, "transaction", transaction)
    monkeypatch.setattr(checkouts, "retry_write", write)
    monkeypatch.setattr(checkouts, "bind_organisation", lambda *_: None)
    monkeypatch.setattr(checkouts, "add_payment", Mock(return_value=(None, True)))
    monkeypatch.setattr(checkouts, "_audit", Mock())
    account.after_write = Mock()
    provider = Mock()
    monkeypatch.setitem(checkouts.PROVIDERS, account.row.provider, lambda _: provider)
    return db, settings, account, provider


@pytest.mark.parametrize("phase", ["notice", "refresh", "paid", "closed", "empty", "failed", "last_empty", "last_failed"])
def test_schema_refusal_stops_lookup_and_all_later_pages(lookup, phase):
    db, settings, account, provider = lookup
    if phase in ("notice", "refresh"):
        db.scalars.return_value = []
    if phase.startswith("last_"):
        account.pages.pop()

    def answer(invoice):
        assert not account.active
        db.scalars.return_value = []
        if phase.endswith("failed"):
            raise providers.unavailable()
        payments = (providers.Received("paid", 500, "SAR"),) if phase == "paid" else ()
        return providers.Outcome(payments, phase in ("paid", "closed"))

    provider.look_up.side_effect = answer
    with pytest.raises(Problem) as error:
        if phase == "notice":
            checkouts.notice(None, REFERENCE, account.pages[0].token, settings)
        else:
            checkouts.sync(None, REFERENCE, settings)
    assert error.value.code == "MIGRATION_REQUIRED"
    if phase == "notice":
        db.scalar.assert_not_called()
    assert provider.look_up.call_count == (0 if phase in ("notice", "refresh") else 1)
    assert not any(page.closed for page in account.pages)
    checkouts.add_payment.assert_not_called()
    checkouts._audit.assert_not_called()


def test_schema_change_between_pages_prevents_the_next_lookup(lookup):
    db, settings, account, provider = lookup
    provider.look_up.return_value = providers.Outcome((), True)

    def changed():
        db.scalars.return_value = []

    account.after_write.side_effect = changed
    with pytest.raises(Problem) as error:
        checkouts.sync(None, REFERENCE, settings)
    assert error.value.code == "MIGRATION_REQUIRED"
    provider.look_up.assert_called_once()
    assert [page.closed for page in account.pages] == [True, False]


def test_failed_lookup_still_allows_later_payment_on_compatible_schema(lookup):
    db, settings, account, provider = lookup
    provider.look_up.side_effect = [providers.unavailable(), providers.Outcome((providers.Received("paid", 500, "SAR"),), True)]
    with pytest.raises(Problem) as error:
        checkouts.sync(None, REFERENCE, settings)
    assert error.value.code == "PAYMENT_PROVIDER_UNAVAILABLE"
    assert [call.args[0].reference for call in provider.look_up.call_args_list] == [REFERENCE, "second"]
    assert [page.closed for page in account.pages] == [False, True]
    checkouts.add_payment.assert_called_once()
    checkouts._audit.assert_called_once_with(db, account.pages[1])


def test_page_reuse_requires_a_current_generation_and_valid_lifetime(checkout):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    assert KEY not in repr(prepared) and prepared.token not in repr(prepared)
    assert 43 < len(prepared.token) <= m.BillingCheckout.token.type.length
    assert checkouts.keep(db, actor, prepared, providers.Page(REFERENCE, URL), settings) == URL
    assert checkouts.prepare(db, actor, settings) == URL
    page, = account.pages
    page.expires_at = m.now() + timedelta(minutes=30)
    assert isinstance(checkouts.prepare(db, actor, settings), checkouts.Prepared)
    page.expires_at = prepared.expires_at
    for token in ("a" * 43, "v2." + prepared.token[3:], prepared.token[:-1], prepared.token + "x"):
        page.token = token
        assert isinstance(checkouts.prepare(db, actor, settings), checkouts.Prepared)
    page.token = prepared.token
    account.row.secret_ciphertext = checkouts.encrypt_secret(OTHER, checkouts.SECRET_CONTEXT, settings)
    assert isinstance(checkouts.prepare(db, actor, settings), checkouts.Prepared)


@pytest.mark.parametrize("change", [
    {"identity_id": "other"}, {"department_id": "other"}, {"session_id": "other"},
    {"organisation_id": "other"}, {"roles": frozenset({"staff"})},
])
def test_only_the_opening_session_can_finish(checkout, change):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    with pytest.raises(Problem) as error:
        checkouts.keep(db, replace(actor, **change), prepared, providers.Page(REFERENCE, URL), settings)
    assert error.value.code == "FORBIDDEN" and not account.pages


@pytest.mark.parametrize("change,code", [
    ("currency", "CHECKOUT_CHANGED"), ("partial", "CHECKOUT_CHANGED"), ("expired", "CHECKOUT_CHANGED"),
    ("settled", "NOTHING_TO_PAY"), ("credit", "NOTHING_TO_PAY"), ("settings", "CHECKOUT_CHANGED"),
    ("disabled", "PAYMENT_PROVIDER_OFF"),
])
def test_page_is_saved_only_for_current_terms(checkout, change, code):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    if change == "currency":
        db.scalar.return_value = "EUR"
    elif change == "expired":
        prepared = replace(prepared, expires_at=m.now())
    elif change == "settings":
        account.row.revision += 1
    elif change == "disabled":
        account.row.enabled = False
    else:
        account.owed = {"partial": 400, "settled": 0, "credit": -1}[change]
    with pytest.raises(Problem) as error:
        checkouts.keep(db, actor, prepared, providers.Page(REFERENCE, URL), settings)
    assert error.value.code == code and not account.pages


@pytest.mark.parametrize("changes", [
    {"callback_url": "https://past.example.test" + PATH + "x"},
    {"callback_url": "https://past.example.test" + PATH.replace("organisation", "other")},
    {"callback_url": 1}, {"callback_url": ""}, {"callback_url": "https://["},
    {"amount": 499}, {"amount": "500"}, {"currency": "USD"}, {"id": "different"},
    {"url": URL + "-other"}, {"amount": None}, {"currency": None}, {"url": None},
])
def test_unconfirmed_invoice_cannot_report_a_payment_or_closure(monkeypatch, changes):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, False)
    response = {"id": REFERENCE, "status": "paid", "url": URL, "amount": 500, "currency": "SAR",
                "payments": [{"status": "paid", "id": "payment", "amount": 500, "currency": "SAR",
                              "callback_url": "https://past.example.test" + PATH}], **changes}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert error.value.code == "PAYMENT_PAGE_UNCONFIRMED"
    assert PATH not in str(error.value) and URL not in str(error.value)


@pytest.mark.parametrize("current,fields", [
    (True, {}), (False, {"callback_url": "https://past.example.test" + PATH}),
    (False, {"url": URL, "amount": 500, "currency": "SAR"}),
])
def test_authenticated_invoice_evidence(monkeypatch, current, fields):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, current)
    response = {"id": REFERENCE, "status": "expired", **fields}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    assert provider.look_up(invoice) == providers.Outcome((), True)


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("status", ["paid", "captured"])
def test_each_payment_must_belong_to_the_invoice(monkeypatch, current, status):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, current)
    payment = {"id": "payment", "status": status, "amount": 500, "currency": "SAR",
               "callback_url": "https://pay.example.test/payer-return"}
    response = {"id": REFERENCE, "url": URL, "amount": 500, "currency": "SAR", "status": "paid",
                "payments": [{"id": "attempt", "status": "failed", "invoice_id": REFERENCE}, payment]}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    expected = providers.Outcome((providers.Received("payment", 500, "SAR"),), True)
    assert provider.look_up(invoice) == expected
    payment["invoice_id"] = "00000000-0000-4000-8000-000000000002"
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert error.value.code == "PAYMENT_PAGE_UNCONFIRMED"
    payment["invoice_id"] = REFERENCE
    assert provider.look_up(invoice) == expected


@pytest.mark.parametrize("payments", [
    {}, None, [None], [{"status": "failed", "invoice_id": None}], [{"status": "failed", "invoice_id": [REFERENCE]}],
])
def test_incomplete_payment_evidence_cannot_close_an_invoice(monkeypatch, payments):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, True)
    response = {"id": REFERENCE, "status": "expired", "payments": payments}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert error.value.code == "PAYMENT_PAGE_UNCONFIRMED"


@pytest.mark.parametrize("changes", [{"amount": 100}, {"currency": "USD"}, {"callback_url": "https://other.example.test/"}])
def test_provider_creation_must_agree_with_the_request(checkout, monkeypatch, changes):
    db, actor, settings, _ = checkout
    prepared = checkouts.prepare(db, actor, settings)
    response = {"id": REFERENCE, "url": URL, **changes}
    monkeypatch.setattr(providers.Moyasar, "_call", lambda *args: response)
    with pytest.raises(Problem) as error:
        checkouts.open_page(None, prepared)
    assert error.value.code == "PAYMENT_PROVIDER_UNAVAILABLE"
