"""Hosted checkout decisions with a fixed account and synthetic invoice responses."""
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from apps.api import models as m
from apps.api import schema
from apps.api.auth import Actor
from apps.api.errors import Problem
from apps.api.services import checkouts, payment_providers as providers
from apps.api.settings import Settings
from packages.contracts.schemas import BillingAccount, CheckoutRefresh, INVOICE_LIMITS, MAX_DB_INT, PaymentInput
from .api_command_cases import DATA_KEY_ATTR
from .clock_support import freeze_clock

REFERENCE = "00000000-0000-4000-8000-000000000001"
URL = "https://pay.example.test/invoice"
PATH = "/api/billing/notices/organisation/synthetic"
KEY = "sk_test_synthetic_same"
OTHER = "sk_test_other_same"
BIGINT_MAX = 2**63 - 1
OVERSIZED = (2**63, 2**64)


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
    db.get.return_value = SimpleNamespace(name="Synthetic")
    db.scalar.return_value = "SAR"
    db.begin_nested.side_effect = nullcontext
    monkeypatch.setattr(checkouts, "reconciliation_pending", lambda db, org: any(
        p.reconciliation is not None and p.organisation_id == org for p in account.pages))

    def save(page):
        page.id, page.closed, page.revision = page.reference, False, 1
        account.pages.append(page)

    db.add.side_effect = save
    monkeypatch.setattr(checkouts, "_subscription", lambda *args, **kwargs: object())
    monkeypatch.setattr(checkouts, "_provider", lambda *args, **kwargs: row)
    monkeypatch.setattr(checkouts, "_settings", lambda db: SimpleNamespace(name="Synthetic"))
    monkeypatch.setattr(checkouts, "balance", lambda *args: account.owed)
    monkeypatch.setattr(checkouts, "open_checkouts", lambda *args, **kwargs: account.pages)
    monkeypatch.setattr(checkouts, "_outstanding", lambda *args: sum(not page.closed for page in account.pages))
    monkeypatch.setattr(checkouts, "transaction", lambda engine, **kwargs: nullcontext(db))
    monkeypatch.setattr(checkouts, "bind_organisation", lambda *args: None)
    monkeypatch.setattr(checkouts, "retry_write", lambda engine, record: record(db))
    monkeypatch.setattr(providers.Moyasar, "_call", lambda self, method, path: {
        "id": REFERENCE, "status": "initiated", "payments": [], "amount": account.owed, "currency": "SAR", "url": URL})
    return db, actor, settings, account


def verified_prepare(db, actor, settings):
    _, proof = checkouts._sync(None, actor.organisation_id, settings, explicit=True, paying=True)
    return checkouts.prepare(db, actor, settings, confirmation=proof)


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
    first.id, first.closed, first.revision = "first", False, 1
    account.pages.append(m.BillingCheckout(id="second", organisation_id=actor.organisation_id, provider="moyasar",
                                           reference="second", url=URL, amount_minor=500, currency="SAR",
                                           token="other", closed=False, revision=1))
    account.active = False

    @contextmanager
    def transaction(engine, **kwargs):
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
    monkeypatch.setattr(checkouts, "add_payment", Mock(side_effect=lambda db, org, source, reference, amount, day: (
        m.BillingPayment(reference=reference, amount_minor=amount), True)))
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
    assert not any(page.closed or page.reconciliation for page in account.pages)
    checkouts.add_payment.assert_not_called()
    checkouts._audit.assert_not_called()


@pytest.mark.parametrize("evidence", ["paid", "closed", "pending", "failed"])
def test_schema_change_while_recording_evidence_refuses_the_commit(lookup, evidence):
    """The final check raises inside the write, so the payment, closure or hold rolls back with its transaction."""
    db, settings, account, provider = lookup
    paid = (providers.Received("paid", 300, "SAR"),) if evidence == "paid" else ()
    pending = frozenset({"attempt"}) if evidence == "pending" else frozenset()
    provider.look_up.side_effect = ([providers.UnconfirmedPayment({"attempt"})] if evidence == "failed"
                                    else [providers.Outcome(paid, evidence == "closed", pending)])

    def changed():
        db.scalars.return_value = []

    db.flush.side_effect = changed
    with pytest.raises(Problem) as error:
        checkouts.sync(None, REFERENCE, settings)
    assert error.value.code == "MIGRATION_REQUIRED"
    provider.look_up.assert_called_once()
    account.after_write.assert_not_called()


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
        checkouts.sync(None, account.pages[0].organisation_id, settings)
    assert error.value.code == "PAYMENT_PROVIDER_UNAVAILABLE"
    assert [call.args[0].reference for call in provider.look_up.call_args_list] == [REFERENCE, "second"]
    assert [page.closed for page in account.pages] == [False, True]
    assert [page.reconciliation is not None for page in account.pages] == [True, False]
    checkouts.add_payment.assert_called_once()
    checkouts._audit.assert_called_once_with(db, account.pages[1])


def test_page_reuse_requires_a_current_generation_and_valid_lifetime(checkout):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    assert KEY not in repr(prepared) and prepared.token not in repr(prepared)
    assert 43 < len(prepared.token) <= m.BillingCheckout.token.type.length
    assert checkouts.keep(db, actor, prepared, providers.Page(REFERENCE, URL), settings) == URL
    assert verified_prepare(db, actor, settings) == URL
    page, = account.pages
    page.expires_at = m.now() + timedelta(minutes=30)
    assert isinstance(verified_prepare(db, actor, settings), checkouts.Prepared)
    page.expires_at = prepared.expires_at
    for token in ("a" * 43, "v2." + prepared.token[3:], prepared.token[:-1], prepared.token + "x"):
        page.token = token
        assert isinstance(verified_prepare(db, actor, settings), checkouts.Prepared)
    page.token = prepared.token
    account.row.secret_ciphertext = checkouts.encrypt_secret(OTHER, checkouts.SECRET_CONTEXT, settings)
    assert isinstance(verified_prepare(db, actor, settings), checkouts.Prepared)


@pytest.mark.parametrize("amount", OVERSIZED)
def test_checkout_limit_applies_before_creation_and_reuse(checkout, amount):
    db, actor, settings, account = checkout
    account.owed = amount
    with pytest.raises(Problem) as error:
        checkouts.prepare(db, actor, settings)
    assert (error.value.status, error.value.code) == (409, "CHECKOUT_AMOUNT_LIMIT")

    account.owed = BIGINT_MAX
    prepared = checkouts.prepare(db, actor, settings)
    assert prepared.page.amount_minor == BIGINT_MAX
    checkouts.keep(db, actor, prepared, providers.Page(REFERENCE, URL), settings)
    assert verified_prepare(db, actor, settings) == URL
    # A matching page issued before the limit must not be handed out again.
    account.pages[0].amount_minor = account.owed = amount
    with pytest.raises(Problem) as error:
        checkouts.prepare(db, actor, settings)
    assert error.value.code == "CHECKOUT_AMOUNT_LIMIT"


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
    {"id": "different", "callback_url": "https://past.example.test" + PATH},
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
    assert not isinstance(error.value, providers.UnconfirmedPayment)
    assert PATH not in str(error.value) and URL not in str(error.value)


@pytest.mark.parametrize("current,fields", [
    (True, {}), (False, {"callback_url": "https://past.example.test" + PATH}),
    (False, {"url": URL, "amount": 500, "currency": "SAR"}),
])
def test_authenticated_invoice_evidence(monkeypatch, current, fields):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, current)
    response = {"id": REFERENCE, "status": "expired", "payments": [], **fields}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    assert provider.look_up(invoice) == providers.Outcome((), True)


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.parametrize("status", ["paid", "captured"])
def test_each_payment_must_belong_to_the_invoice(monkeypatch, current, status):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, current)
    payment = {"id": "payment", "status": status, "amount": 500, "currency": "SAR",
               "captured": 500 if status == "captured" else 0,
               "callback_url": "https://pay.example.test/payer-return"}
    response = {"id": REFERENCE, "url": URL, "amount": 500, "currency": "SAR", "status": "paid",
                "payments": [{"id": "attempt", "status": "failed", "invoice_id": REFERENCE}, payment]}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    expected = providers.Outcome((providers.Received("payment", 500, "SAR"),), True,
                                 declined=frozenset({"attempt"}), paid_in_full=True)
    assert provider.look_up(invoice) == expected
    payment["invoice_id"] = "00000000-0000-4000-8000-000000000002"
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert error.value.code == "PAYMENT_PAGE_UNCONFIRMED"
    payment["invoice_id"] = REFERENCE
    assert provider.look_up(invoice) == expected


@pytest.mark.parametrize("fields,expected", [
    ({"status": "paid"}, 500), ({"status": "paid", "captured": 0}, 500), ({"status": "paid", "captured": 500}, 500),
    ({"status": "captured", "captured": 500}, 500), ({"status": "captured", "captured": 300}, 300),
    ({"status": "captured", "captured": 1}, 1), ({"status": "authorized", "captured": 0}, None),
    ({"status": "paid", "amount": MAX_DB_INT}, MAX_DB_INT),
    ({"status": "captured", "amount": MAX_DB_INT, "captured": MAX_DB_INT}, MAX_DB_INT),
    ({"status": "captured", "amount": MAX_DB_INT, "captured": 300}, 300),
    *(({"status": "paid", "amount": n}, n) for n in (MAX_DB_INT + 1, BIGINT_MAX)),
    *(({"status": "captured", "amount": n, "captured": n}, n) for n in (MAX_DB_INT + 1, BIGINT_MAX)),
    ({"status": "captured", "amount": BIGINT_MAX, "captured": 300}, 300),
])
def test_only_settled_amounts_are_received(monkeypatch, fields, expected):
    provider = providers.Moyasar(KEY)
    payment = {"id": "payment", "amount": 500, "currency": "SAR", **fields}
    invoice = providers.Invoice(REFERENCE, URL, payment["amount"], "SAR", PATH, True)
    response = {"id": REFERENCE, "status": "initiated", "payments": [payment]}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    payments = () if expected is None else (providers.Received("payment", expected, "SAR"),)
    pending = frozenset() if expected else frozenset({"payment"})
    assert provider.look_up(invoice) == providers.Outcome(payments, False, pending)


INVALID_AMOUNTS = (None, "300", True, 300.0, 1.5, 0, -1, float("inf"), float("-inf"), float("nan"), *OVERSIZED)


@pytest.mark.parametrize("fields", [
    {"status": "captured", "amount": 500}, {"status": "captured", "captured": 300},
    {"status": "captured", "amount": 500, "captured": 501},
    *({"status": "captured", "amount": value, "captured": value} for value in OVERSIZED),
    *({"status": "captured", "amount": 500, "captured": value} for value in INVALID_AMOUNTS),
    *({"status": "captured", "amount": value, "captured": 1} for value in INVALID_AMOUNTS),
    *({"status": "paid", "amount": value} for value in INVALID_AMOUNTS),
    *({"status": "paid", "amount": 500, "captured": value}
      for value in (None, "500", False, True, 0.0, 500.0, -1, 300, 501)),
])
def test_invalid_amount_prevents_payment_and_closure(monkeypatch, fields):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, True)
    response = {"id": REFERENCE, "status": "paid", "payments": [
        {"id": "sale", "status": "paid", "amount": 200, "currency": "SAR"},
        {"id": "payment", "currency": "SAR", **fields},
    ]}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert (error.value.status, error.value.code) == (502, "PAYMENT_PROVIDER_UNAVAILABLE")


@pytest.mark.parametrize("status", ["paid", "captured", "failed"])
@pytest.mark.parametrize("fields", [
    {}, *({"id": value} for value in (None, "", "  ", " ref", "ref ", "ref\t", "a\x00b", False, 5, [], {},
                                     "x" * (INVOICE_LIMITS["reference"] + 1))),
])
def test_transaction_reference_is_required_before_credit_or_closure(monkeypatch, status, fields):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, True)
    attempt = {"status": status, "currency": "SAR", "amount": 500, "captured": 500, **fields}
    response = {"id": REFERENCE, "status": "expired" if status == "failed" else "paid", "payments": [attempt]}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert (error.value.status, error.value.code) == (502, "PAYMENT_PROVIDER_UNAVAILABLE")


def test_repeated_capture_must_agree_on_the_amount(monkeypatch):
    provider = providers.Moyasar(KEY)
    invoice = providers.Invoice(REFERENCE, URL, 500, "SAR", PATH, True)
    reference = "x" * INVOICE_LIMITS["reference"]
    payment = {"id": reference, "status": "captured", "amount": 500, "captured": 300, "currency": "SAR"}
    response = {"id": REFERENCE, "status": "paid", "payments": [payment, payment.copy()]}
    monkeypatch.setattr(provider, "_call", lambda *args: response)
    assert provider.look_up(invoice) == providers.Outcome((providers.Received(reference, 300, "SAR"),), True)
    response["payments"][1]["captured"] = 500
    with pytest.raises(Problem) as error:
        provider.look_up(invoice)
    assert error.value.code == "PAYMENT_PROVIDER_UNAVAILABLE"


@pytest.fixture
def refresh(checkout, monkeypatch):
    db, actor, settings, account = checkout
    prepared = checkouts.prepare(db, actor, settings)
    checkouts.keep(db, actor, prepared, providers.Page(REFERENCE, URL), settings)
    page, = account.pages
    db.get.side_effect = lambda model, key: page if model is m.BillingCheckout else SimpleNamespace(timezone="UTC", name="Test")
    monkeypatch.setattr(checkouts, "open_checkouts", lambda *args, **kwargs: [
        copy(p) for p in account.pages if not p.closed or p.reconciliation is not None])
    stored = m.BillingPayment(reference="payment", amount_minor=300)

    def recorded(db, organisation, provider, reference, amount, day):
        if reference == stored.reference:
            return stored, False
        return m.BillingPayment(reference=reference, amount_minor=amount), False

    monkeypatch.setattr(checkouts, "add_payment", recorded)
    audit = Mock()
    monkeypatch.setattr(checkouts, "_audit", audit)
    attempt = {"id": stored.reference, "status": "captured", "amount": 500, "captured": 500, "currency": "SAR"}
    response = {"id": REFERENCE, "status": "paid", "payments": [attempt]}
    monkeypatch.setattr(providers.Moyasar, "_call", lambda *args: response)

    return page, stored, audit, response


def test_refresh_checks_a_previous_capture_before_closing(checkout, refresh):
    db, actor, settings, account = checkout
    page, stored, audit, response = refresh
    account.owed = 200
    attempts = response["payments"]
    response.update(status="initiated", payments=[])
    prepared = verified_prepare(db, actor, settings)
    response.update(status="paid", payments=attempts)
    with pytest.raises(Problem) as error:
        checkouts.sync(None, actor.organisation_id, settings)
    assert (error.value.status, error.value.code) == (502, "PAYMENT_AMOUNT_MISMATCH")
    assert not page.closed and stored.amount_minor == 300
    with pytest.raises(Problem, match="Do not pay again") as error:
        checkouts.keep(db, actor, prepared, providers.Page("second", URL + "/2"), settings)
    assert error.value.code == "CHECKOUT_RECONCILIATION" and account.pages == [page]
    with pytest.raises(Problem, match="Do not pay again"):
        checkouts.prepare(db, replace(actor, session_id="new"), settings)
    response["payments"][0]["captured"] = 300
    assert checkouts.sync(None, actor.organisation_id, settings) == 0
    assert page.closed and stored.amount_minor == 300
    audit.assert_not_called()
    assert checkouts.prepare(db, actor, settings).page.amount_minor == 200


@pytest.mark.parametrize("later", [
    {"status": "expired"}, {"status": "expired", "payments": []}, {"status": "initiated", "payments": []},
    {"status": "paid", "payments": [{"status": "paid", "id": "different", "amount": 300, "currency": "SAR"}]},
])
def test_omitted_capture_cannot_unlock_a_matching_page(checkout, refresh, later):
    db, actor, settings, _ = checkout
    page, _, audit, response = refresh
    attempt = response["payments"][0]
    del attempt["captured"]
    for fields in (response.copy(), later):
        response.clear()
        response.update({"id": REFERENCE, **fields})
        with pytest.raises(Problem, match="Do not pay again"):
            checkouts.sync(None, actor.organisation_id, settings)
        with pytest.raises(Problem, match="Do not pay again"):
            checkouts.prepare(db, actor, settings)
        assert not page.closed
    audit.assert_not_called()
    response.update(status="paid", payments=[{**attempt, "captured": 300}, *later.get("payments", [])])
    assert checkouts.sync(None, actor.organisation_id, settings) == 0 and page.closed


def assert_refresh_held(checkout):
    db, actor, settings, _ = checkout
    with pytest.raises(Problem, match="Do not pay again"):
        checkouts.sync(None, actor.organisation_id, settings)
    with pytest.raises(Problem, match="Do not pay again") as error:
        checkouts.prepare(db, replace(actor, session_id="new"), settings)
    assert error.value.code == "CHECKOUT_RECONCILIATION"


@pytest.mark.parametrize("conflict_first", [False, True])
@pytest.mark.parametrize("dispute", [{"captured": 500}, {"currency": "USD"}, {"captured": None},
                                      {"invoice_id": "wrong"}])
def test_disputed_report_requires_every_settlement(checkout, refresh, dispute, conflict_first):
    _, actor, settings, _ = checkout
    page, _, audit, response = refresh
    corrected = {**response["payments"][0], "captured": 300}
    another = {**corrected, "id": "another", "captured": 100}
    response["payments"] = [{**corrected, **dispute}]
    response["payments"].insert(1 if conflict_first else 0, another)
    assert_refresh_held(checkout)
    for incomplete in ([corrected], [another]):
        response["payments"] = incomplete
        assert_refresh_held(checkout)
        assert not page.closed
    response["payments"] = [corrected, another]
    assert checkouts.sync(None, actor.organisation_id, settings) == 0 and page.closed
    audit.assert_not_called()


@pytest.mark.parametrize("prior_hold", [False, True])
@pytest.mark.parametrize("wrong", [{"amount": 499}, {"currency": "USD"}, {"url": URL + "-other"}])
def test_revised_settings_keep_attempts_from_identified_invoice_with_wrong_terms(
        checkout, refresh, monkeypatch, wrong, prior_hold):
    db, actor, settings, account = checkout
    page, stored, audit, response = refresh
    if prior_hold:
        assert_refresh_held(checkout)
    account.row.revision += 1
    account.owed = 200
    ledger = {stored.reference: stored}

    def record(db, organisation, provider, reference, amount, day):
        if reference in ledger:
            return ledger[reference], False
        account.owed -= amount
        ledger[reference] = m.BillingPayment(reference=reference, amount_minor=amount)
        return ledger[reference], True

    monkeypatch.setattr(checkouts, "add_payment", record)
    callback = settings.public_origin + checkouts._notice_path(actor.organisation_id, page.token)
    paid = {**response["payments"][0], "captured": 300}
    extra = {**paid, "id": "another", "captured": 100}
    declined = {"id": "card", "status": "failed"}
    response.update(callback_url=callback, payments=[paid, extra, {"id": "card", "status": "authorized"}], **wrong)
    assert_refresh_held(checkout)
    for incomplete in ([paid, declined], [paid, extra], [extra, declined]):
        response.update(amount=500, currency="SAR", url=URL, payments=incomplete)
        assert_refresh_held(checkout)
        assert not page.closed and account.owed == 200
    audit.assert_not_called()
    response.update(payments=[paid, extra, declined])
    assert checkouts.sync(None, actor.organisation_id, settings) == 1 and page.closed
    assert checkouts.prepare(db, actor, settings).page.amount_minor == 100
    audit.assert_called_once_with(db, page)


@pytest.mark.parametrize("invalid", [False, True])
def test_new_evidence_from_a_partial_correction_survives_omission(checkout, refresh, invalid):
    _, actor, settings, _ = checkout
    page, _, audit, response = refresh
    old = {**response["payments"][0], "captured": 300}
    assert_refresh_held(checkout)
    new = {**old, "id": "new", "captured": 100}
    if invalid:
        response["payments"] = [{**old, "captured": None}, new, {"id": "card", "status": "authorized"}]
    else:
        response["payments"] = [new]
    assert_refresh_held(checkout)
    response["payments"] = [old]
    assert_refresh_held(checkout)
    response["payments"].append(new)
    if invalid:
        assert_refresh_held(checkout)
        response["payments"].append({"id": "card", "status": "failed"})
    assert checkouts.sync(None, actor.organisation_id, settings) == 0 and page.closed
    audit.assert_not_called()


@pytest.mark.parametrize("fields", [{"status": "initiated"}, {"status": "expired"},
                                    {"status": "unexpected", "payments": []}, {"payments": []}])
def test_incomplete_first_report_requires_verified_unpaid_page(checkout, refresh, fields):
    db, actor, settings, _ = checkout
    page, _, audit, response = refresh
    response.clear()
    response.update(id=REFERENCE, **fields)
    assert_refresh_held(checkout)
    assert not page.closed
    response.update(status="initiated", payments=[])
    assert checkouts.sync(None, actor.organisation_id, settings) == 0
    assert verified_prepare(db, actor, settings) == URL
    audit.assert_not_called()


@pytest.mark.parametrize("state", [None, "unknown"])
def test_invalid_invoice_status_preserves_identified_attempts(checkout, refresh, state):
    _, actor, settings, _ = checkout
    page, _, audit, response = refresh
    paid = {**response["payments"][0], "captured": 300}
    response["payments"] = [paid, {"id": "card", "status": "authorized"}]
    if state is None:
        del response["status"]
    else:
        response["status"] = state
    assert_refresh_held(checkout)
    declined = {"id": "card", "status": "failed"}
    for incomplete in ([paid], [declined]):
        response.update(status="initiated", payments=incomplete)
        assert_refresh_held(checkout)
    response.update(status="paid", payments=[paid, declined])
    assert checkouts.sync(None, actor.organisation_id, settings) == 0 and page.closed
    audit.assert_not_called()


@pytest.mark.parametrize("missing", [[], None, {"status": "paid"},
                                     [{"id": "", "status": "paid", "amount": 300, "currency": "SAR"}]])
def test_unidentified_settlement_is_not_explained_by_another_payment(checkout, refresh, missing):
    _, actor, settings, _ = checkout
    page, _, audit, response = refresh
    other = {**response["payments"][0], "id": "different", "captured": 300}
    if missing is None:
        del response["payments"]
    else:
        response["payments"] = missing
    assert_refresh_held(checkout)
    response.update(amount=500, currency="SAR", payments=[other])
    assert_refresh_held(checkout)
    assert not page.closed
    response["payments"].append({**other, "id": "remainder", "captured": 200})
    if missing:
        # Even an itemized full bill cannot identify an attempt with a malformed ID.
        assert_refresh_held(checkout)
    else:
        assert checkouts.sync(None, actor.organisation_id, settings) == 0 and page.closed
    audit.assert_not_called()


def test_conflicting_pending_and_decline_need_an_unambiguous_answer(checkout, refresh):
    db, actor, settings, _ = checkout
    _, _, audit, response = refresh
    decline = {"id": "card", "status": "failed"}
    response.update(status="failed", payments=[decline, {**decline, "status": "authorized"}])
    assert_refresh_held(checkout)
    response["payments"] = []
    assert_refresh_held(checkout)
    response["payments"] = [decline]
    assert checkouts.sync(None, actor.organisation_id, settings) == 0
    assert verified_prepare(db, actor, settings) == URL
    audit.assert_not_called()


@pytest.mark.parametrize("conflict_first", [False, True])
def test_overlapping_refresh_keeps_the_conflict_until_a_fresh_correction(checkout, refresh, monkeypatch, conflict_first):
    db, actor, settings, _ = checkout
    page, _, audit, response = refresh
    attempt = response["payments"][0]
    correct = {**response, "payments": [{**attempt, "captured": 300}]}
    sibling = {**attempt, "id": "sibling", "captured": 100}

    def interleave(*args):
        monkeypatch.setattr(providers.Moyasar, "_call", lambda *args: response if conflict_first else correct)
        if conflict_first:
            with pytest.raises(Problem, match="Do not pay again"):
                checkouts.sync(None, actor.organisation_id, settings)
        else:
            assert checkouts.sync(None, actor.organisation_id, settings) == 0 and page.closed
        stale = correct if conflict_first else response
        return {**stale, "payments": [*stale["payments"], sibling]}

    monkeypatch.setattr(providers.Moyasar, "_call", interleave)
    with pytest.raises(Problem, match="Do not pay again"):
        checkouts.sync(None, actor.organisation_id, settings)
    with pytest.raises(Problem, match="Do not pay again"):
        checkouts.prepare(db, actor, settings)
    monkeypatch.setattr(providers.Moyasar, "_call", lambda *args: correct)
    assert_refresh_held(checkout)
    correct["payments"].append(sibling)
    assert checkouts.sync(None, actor.organisation_id, settings) == 0
    assert page.reconciliation is None and page.closed
    audit.assert_not_called()


@pytest.mark.parametrize("code", ["DATABASE_NOT_READY", "MIGRATION_REQUIRED", "UNEXPECTED_FAILURE"])
def test_shared_failure_aborts_after_a_deferred_provider_error(checkout, refresh, monkeypatch, code):
    db, actor, settings, account = checkout
    page, _, audit, _ = refresh
    others = [m.BillingCheckout(id=ref, organisation_id=actor.organisation_id, reference=ref, revision=1,
                               token=page.token, url=URL, amount_minor=500, currency="SAR") for ref in ("second", "third")]
    account.pages.extend(others)
    seen = []

    def lookup(self, invoice):
        seen.append(invoice.reference)
        if invoice.reference == REFERENCE:
            raise providers.UnconfirmedPayment({"attempt"})
        return providers.Outcome((providers.Received("paid", 500, "SAR"),), True)

    def refuse(*args):
        raise Problem(503, code, "Unavailable")

    monkeypatch.setattr(providers.Moyasar, "look_up", lookup)
    monkeypatch.setattr(checkouts, "add_payment", refuse)
    pages = {p.id: p for p in account.pages}
    db.get.side_effect = lambda model, key: pages[key] if model is m.BillingCheckout else SimpleNamespace(timezone="UTC")
    with pytest.raises(Problem) as error:
        checkouts.sync(None, actor.organisation_id, settings)
    assert error.value.code == code and seen == [REFERENCE, "second"]
    assert page.reconciliation is not None and others[0].reconciliation is None
    audit.assert_not_called()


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


@pytest.mark.parametrize("amount,status", [
    (9007199254740993, "available"), (8000000000000001, "available"), (BIGINT_MAX, "available"),
    (-2**63, "settled"), (-1, "settled"), (0, "settled"), (2**64, "unavailable"),
])
def test_exact_balance_and_eligibility_are_shared_by_account_and_refresh(checkout, refresh, amount, status):
    db, actor, settings, account = checkout
    account.owed = amount
    account.pages.clear()
    state = checkouts.account_state(db, actor.organisation_id, settings, "SAR")
    expected = {"checkout_status": status, "currency": "SAR", "pay_online": "test" if status == "available" else None,
                "balance_minor": amount, "balance_minor_exact": str(amount)}
    assert state == {**expected, "checkout_open": False}
    reply = checkouts.refresh(None, actor, settings, lambda db: actor)
    assert reply == {**expected, "received": 0}
    assert CheckoutRefresh.model_validate(reply).model_dump() == reply
    if status == "available":
        assert checkouts.prepare(db, actor, settings).page.amount_minor == amount
    else:
        with pytest.raises(Problem) as error:
            checkouts.prepare(db, actor, settings)
        assert error.value.code == ("NOTHING_TO_PAY" if amount <= 0 else "CHECKOUT_AMOUNT_LIMIT")


def test_checkout_requires_explicit_status_and_canonical_exact_amount(checkout):
    db, actor, settings, _ = checkout
    state = checkouts.account_state(db, actor.organisation_id, settings, "SAR")
    for model, fields in ((BillingAccount, dict(state, organisation_name="Synthetic", today="2026-01-01",
                                                details=None, invoices=[], payments=[])),
                          (CheckoutRefresh, {k: v for k, v in dict(state, received=0).items() if k != "checkout_open"})):
        model.model_validate(fields)
        for key in ("checkout_status", "balance_minor_exact"):
            with pytest.raises(ValidationError) as error:
                model.model_validate({k: v for k, v in fields.items() if k != key})
            assert error.value.errors()[0]["loc"] == (key,)
        for invalid in ("+500", "0500", "5e2", "500.0", "-0"):
            with pytest.raises(ValidationError):
                model.model_validate(dict(fields, balance_minor_exact=invalid))


def test_manual_amount_limit_and_zero_refusal_are_unchanged():
    assert INVOICE_LIMITS["amount_minor"] == MAX_DB_INT
    fields = dict(received_on="2026-01-01", reference="synthetic", reason="Test payment")
    for amount in (-MAX_DB_INT, -1, 1, MAX_DB_INT):
        assert PaymentInput(**fields, amount_minor=amount).amount_minor == amount
    for amount in (-MAX_DB_INT - 1, 0, MAX_DB_INT + 1):
        with pytest.raises(ValidationError):
            PaymentInput(**fields, amount_minor=amount)


@pytest.mark.parametrize("change", ["generation", "amount", "currency", "new", "revision", "closed", "hold", "disabled"])
@pytest.mark.parametrize("direct", [False, True])
def test_stale_unpaid_lookup_cannot_authorise_checkout(checkout, refresh, change, direct):
    db, actor, settings, account = checkout
    page, _, _, response = refresh
    response.update(status="initiated", payments=[])

    def reauthorise(db):
        if change == "generation":
            account.row.revision += 1
        elif change == "amount":
            account.owed -= 1
        elif change == "currency":
            db.scalar.return_value = "EUR"
        elif change == "new":
            other = copy(page)
            other.id = "other"
            account.pages.append(other)
        elif change == "revision":
            page.revision += 1
        elif change == "closed":
            page.closed = True
        elif change == "hold":
            page.reconciliation = {}
        else:
            account.row.enabled = False
        return actor

    if direct:
        with pytest.raises(Problem) as error:
            checkouts.checkout(None, actor, settings, reauthorise)
        assert error.value.status == 409
        return
    reply = checkouts.refresh(None, actor, settings, reauthorise)
    expected = {"hold": "reconciliation_required", "disabled": "reconciliation_required", "closed": "unavailable"}
    assert reply["checkout_status"] == expected.get(change, "refresh_required")
    assert reply["received"] == 0 and reply["pay_online"] is None
    assert reply["balance_minor_exact"] == str(account.owed)


@pytest.mark.parametrize("change", [
    {"organisation_id": "other"}, {"department_id": "other"}, {"identity_id": "other"}, {"session_id": "new"},
    {"roles": frozenset({"staff"})}, {"support_grant_id": "read-only"},
])
@pytest.mark.parametrize("action", [checkouts.refresh, checkouts.checkout])
def test_refresh_reauthorises_the_same_payer(checkout, refresh, change, action):
    _, actor, settings, _ = checkout
    refresh[-1].update(status="initiated", payments=[])
    with pytest.raises(Problem) as error:
        action(None, actor, settings, lambda db: replace(actor, **change))
    assert error.value.status == 403


def test_only_a_complete_refresh_can_confirm_an_open_page(checkout, refresh, monkeypatch):
    db, actor, settings, _ = checkout
    page, _, _, response = refresh
    response.update(status="initiated", payments=[])
    assert checkouts.account_state(db, actor.organisation_id, settings, "SAR")["checkout_status"] == "refresh_required"
    with monkeypatch.context() as patch:
        patch.setattr(checkouts, "TIMEOUT", -1)
        with pytest.raises(Problem, match="Do not pay again"):
            checkouts.checkout(None, actor, settings, lambda db: actor)
        assert checkouts.refresh(None, actor, settings, lambda db: actor)["checkout_status"] == "refresh_required"
    assert checkouts.refresh(None, actor, settings, lambda db: actor)["checkout_status"] == "available"
    assert checkouts.checkout(None, actor, settings, lambda db: actor) == page.url
    assert checkouts.account_state(db, actor.organisation_id, settings, "SAR")["checkout_status"] == "refresh_required"
    response["payments"] = [{"id": "pending", "status": "authorized"}]
    assert checkouts.refresh(None, actor, settings, lambda db: actor)["checkout_status"] == "reconciliation_required"
    response["payments"][0]["status"] = "failed"
    assert checkouts.refresh(None, actor, settings, lambda db: actor)["checkout_status"] == "available"
    assert checkouts.checkout(None, actor, settings, lambda db: actor) == page.url


@pytest.mark.parametrize("change,code", [
    ("disabled", "PAYMENT_PROVIDER_OFF"), ("provider", "PAYMENT_PROVIDER_OFF"), ("production", "PAYMENT_PROVIDER_OFF"),
    ("key", "PAYMENT_PROVIDER_KEY"), ("subscription", "NOTHING_TO_PAY"), ("currency", "NOTHING_TO_PAY"),
])
def test_unavailable_account_and_direct_checkout_agree(checkout, monkeypatch, change, code):
    db, actor, settings, account = checkout
    if change == "disabled":
        account.row.enabled = False
    elif change == "provider":
        account.row.provider = "unknown"
    elif change == "production":
        object.__setattr__(settings, "deployment", "production")
    elif change == "key":
        account.row.secret_ciphertext = "unreadable"
    elif change == "subscription":
        monkeypatch.setattr(checkouts, "_subscription", lambda *args, **kwargs: None)
    else:
        db.scalar.return_value = None
        monkeypatch.setattr(checkouts, "_subscription", lambda *args, **kwargs: SimpleNamespace(terms={"currency": "SAR"}))
    state = checkouts.account_state(db, actor.organisation_id, settings, db.scalar.return_value)
    assert state["checkout_status"] == "unavailable" and state["pay_online"] is None
    with pytest.raises(Problem) as error:
        checkouts.prepare(db, actor, settings)
    assert error.value.code == code


def test_pending_page_precedes_another_confirmed_payment(checkout, refresh, monkeypatch):
    db, actor, settings, account = checkout
    page, _, _, _ = refresh
    other = m.BillingCheckout(id="second", organisation_id=actor.organisation_id, reference="second", revision=1,
                              token=page.token, url=URL, amount_minor=500, currency="SAR", expires_at=page.expires_at)
    account.pages.append(other)
    pages = {p.id: p for p in account.pages}
    db.get.side_effect = lambda model, key: pages[key] if model is m.BillingCheckout else SimpleNamespace(timezone="UTC")

    def record(*args):
        account.owed -= 500
        return m.BillingPayment(amount_minor=500), True

    def lookup(self, invoice):
        if invoice.reference == REFERENCE:
            return providers.Outcome((), False, pending=frozenset({"attempt"}))
        return providers.Outcome((providers.Received("payment", 500, "SAR"),), True)

    monkeypatch.setattr(checkouts, "add_payment", record)
    monkeypatch.setattr(providers.Moyasar, "look_up", lookup)
    reply = checkouts.refresh(None, actor, settings, lambda db: actor)
    assert reply == {"received": 1, "checkout_status": "reconciliation_required", "balance_minor": 0,
                     "balance_minor_exact": "0", "pay_online": None, "currency": "SAR"}
    assert page.reconciliation is not None and other.closed


@pytest.mark.parametrize("change", ["disabled", "missing", "unreadable", "unknown", "platform", "backlog"])
@pytest.mark.parametrize("owed", [500, -1])
def test_unverifiable_attempts_are_distinct_from_offline_billing(checkout, refresh, monkeypatch, change, owed):
    db, actor, settings, account = checkout
    page, _, _, response = refresh
    response.update(status="initiated", payments=[])
    page.expires_at = m.now() - checkouts.LATE - timedelta(days=1)
    account.owed = owed
    if change == "platform":
        settings = None
        monkeypatch.setattr(checkouts, "_key", lambda *args: pytest.fail("platform read decrypted a key"))
    elif change == "missing":
        monkeypatch.setattr(checkouts, "_provider", lambda *args, **kwargs: None)
    elif change == "disabled":
        account.row.enabled = False
    elif change == "unknown":
        account.row.provider = "unknown"
    elif change == "unreadable":
        account.row.secret_ciphertext = "unreadable"
    else:
        account.pages.extend(copy(page) for _ in range(checkouts.CHECKOUTS_PER_HOUR))
        for i, item in enumerate(account.pages):
            item.id = str(i)
    state = checkouts.account_state(db, actor.organisation_id, settings, "SAR")
    assert not state["checkout_open"] and state["pay_online"] is None
    assert state["checkout_status"] == "reconciliation_required"
    if settings:
        reply = checkouts.refresh(None, actor, settings, lambda db: actor)
        assert reply["checkout_status"] == "reconciliation_required" and reply["pay_online"] is None
    account.pages.clear()
    if change != "backlog":
        state = checkouts.account_state(db, actor.organisation_id, settings, "SAR")
        assert state["checkout_status"] == ("unavailable" if owed > 0 else "settled")


def test_a_new_unverified_page_blocks_both_prepare_and_keep(checkout, refresh):
    db, actor, settings, account = checkout
    page = account.pages.pop()
    prepared = checkouts.prepare(db, actor, settings)
    account.pages.append(page)
    with pytest.raises(Problem, match="Do not pay again"):
        checkouts.prepare(db, actor, settings)
    page.expires_at = m.now() - checkouts.LATE - timedelta(days=1)
    with pytest.raises(Problem, match="Do not pay again"):
        checkouts.keep(db, actor, prepared, providers.Page("second", URL + "/2"), settings)
    assert account.pages == [page]


@pytest.mark.parametrize("change", ["paid", "pending", "revised", "new", "unpaid"])
def test_old_page_is_checked_again_before_returning_a_replacement(checkout, refresh, monkeypatch, change):
    _, actor, settings, account = checkout
    page, _, audit, response = refresh
    page.expires_at = m.now() - checkouts.LATE - timedelta(days=1)
    response.update(status="initiated", payments=[])
    monkeypatch.setattr(checkouts, "enforce", lambda *args: None)

    def record(*args):
        account.owed -= 500
        return m.BillingPayment(reference="sale", amount_minor=500), True

    def opened(engine, prepared):
        if change == "paid":
            response.update(status="paid", payments=[dict(id="sale", status="paid", amount=500, currency="SAR")])
        elif change == "pending":
            response.update(payments=[dict(id="attempt", status="authorized")])
        elif change == "revised":
            page.revision += 1
        elif change == "new":
            other = copy(page)
            other.id = "other"
            account.pages.append(other)
        return providers.Page("new", URL + "/new")

    monkeypatch.setattr(checkouts, "open_page", opened)
    monkeypatch.setattr(checkouts, "add_payment", record)
    if change == "unpaid":
        assert checkouts.checkout(None, actor, settings, lambda db: actor) == URL + "/new"
        assert [p.reference for p in account.pages] == [REFERENCE, "new"]
    else:
        with pytest.raises(Problem) as error:
            checkouts.checkout(None, actor, settings, lambda db: actor)
        assert error.value.code == {"paid": "NOTHING_TO_PAY", "pending": "CHECKOUT_RECONCILIATION"}.get(
            change, "CHECKOUT_CHANGED")
        assert all(p.reference != "new" for p in account.pages)
    assert audit.call_count == int(change == "paid")
    assert (page.reconciliation is not None) == (change == "pending")


@pytest.mark.parametrize("action", [checkouts.refresh, checkouts.checkout])
def test_schema_change_after_the_lookup_refuses_the_status_and_the_page(checkout, refresh, action):
    db, actor, settings, account = checkout
    page, _, audit, response = refresh
    response.update(status="initiated", payments=[])

    def migrated(db):
        db.scalars.return_value = []
        return actor

    with pytest.raises(Problem) as error:
        action(None, actor, settings, migrated)
    assert error.value.code == "MIGRATION_REQUIRED"
    assert account.pages == [page] and page.reconciliation is None and not page.closed
    audit.assert_not_called()


def test_schema_change_while_a_page_opens_stores_and_returns_nothing(checkout, monkeypatch):
    db, actor, settings, account = checkout
    monkeypatch.setattr(checkouts, "enforce", lambda *args: None)

    def opened(self, request):
        db.scalars.return_value = []
        return providers.Page(REFERENCE, URL)

    monkeypatch.setattr(providers.Moyasar, "open_page", opened)
    with pytest.raises(Problem) as error:
        checkouts.checkout(None, actor, settings, lambda db: actor)
    assert error.value.code == "MIGRATION_REQUIRED" and not account.pages
