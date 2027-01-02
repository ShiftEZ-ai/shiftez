"""Billing output must survive number rounding in a client without changing the ledger."""
from copy import deepcopy
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api.services import invoices
from packages.contracts import schemas as s

DAY = date(2026, 1, 1)
ROW_ID = "00000000-0000-0000-0000-000000000001"
LARGE = 9_007_199_254_740_993
PARTIAL = 8_000_000_000_000_001


@pytest.mark.parametrize(("quantity", "unit", "tax", "amount", "paid", "status"), [
    (LARGE, 1, LARGE, PARTIAL, PARTIAL, "open"),
    (1, LARGE, 0, LARGE, LARGE, "paid"),
    (1, PARTIAL, 0, PARTIAL, PARTIAL, "paid"),
    (1, -LARGE, -LARGE, -PARTIAL, 0, "credit"),
    (3, 500, 225, 1725, 1725, "paid"),
    (1, 0, 0, 0, 0, "credit"),
])
def test_settled_invoice_and_payment_keep_the_original_integers(quantity, unit, tax, amount, paid, status):
    subtotal = quantity * unit
    rate = 10_000 if tax == subtotal else 1500 if tax else 0
    line = dict(description="Synthetic item", quantity=quantity, unit_minor=unit, amount_minor=subtotal, tax_rate_bp=rate)
    row = SimpleNamespace(
        id=ROW_ID, number="SYN-1", issued_on=DAY, due_on=DAY, period_starts_on=DAY, period_ends_on=date(2026, 2, 1),
        currency="SAR", lines=[line], subtotal_minor=subtotal, tax_name="Tax", taxes=[dict(rate_bp=rate, amount_minor=tax)],
        tax_minor=tax, total_minor=subtotal + tax, seller={"name": "Seller"}, buyer={"name": "Buyer"},
    )
    payment = SimpleNamespace(id=ROW_ID, received_on=DAY, amount_minor=amount, source="recorded", reference="SYN-1")
    before = deepcopy((row, payment))
    result, = invoices.settled([row], [payment], DAY)
    invoice = s.Invoice.model_validate(result).model_dump(mode="json")
    received = invoices._values(payment, s.Payment)
    assert (row, payment) == before
    assert invoice["status"] == status
    for record, expected in [
        (invoice, dict(subtotal_minor=subtotal, tax_minor=tax, total_minor=subtotal + tax, paid_minor=paid)),
        (invoice["lines"][0], dict(quantity=quantity, unit_minor=unit, amount_minor=subtotal)),
        (invoice["taxes"][0], dict(amount_minor=tax)),
        (received, dict(amount_minor=amount)),
    ]:
        for key, number in expected.items():
            assert record[key] == number
            assert record[f"{key}_exact"] == str(number)


@pytest.mark.parametrize("invalid", ["+1", "01", "-0", "1.0", "1e0", " 1", "2", 1, None])
def test_exact_integer_must_be_canonical_and_match_the_number(invalid):
    with pytest.raises(ValidationError):
        s.InvoiceTax.model_validate(dict(rate_bp=100, amount_minor=1, amount_minor_exact=invalid))


def test_manual_payment_input_remains_bounded_and_numeric():
    fields = dict(received_on=DAY, reference="SYN-1", reason="Synthetic payment")
    for amount in (-s.MAX_DB_INT, s.MAX_DB_INT):
        value = dict(fields, amount_minor=amount)
        assert s.PaymentInput.model_validate(value).model_dump() == value
    for amount in (0, "1", True, s.MAX_DB_INT + 1, -s.MAX_DB_INT - 1, LARGE):
        with pytest.raises(ValidationError):
            s.PaymentInput.model_validate(dict(fields, amount_minor=amount))
    with pytest.raises(ValidationError):
        s.PaymentInput.model_validate(dict(fields, amount_minor=1, amount_minor_exact="1"))


@pytest.mark.parametrize("path", ["web/src/generated.ts", "web-v2/src/contracts/types.ts", "web-v2/src/contracts/openapi.ts"])
def test_both_clients_require_numbers_and_exact_strings_on_outputs_only(path):
    source = (Path(__file__).resolve().parents[1] / "apps" / path).read_text(encoding="utf-8")

    def fields(name):
        return source.split(f"export type {name} = {{", 1)[1].split("};", 1)[0]

    for name, keys in {
        "Invoice": ["subtotal_minor", "tax_minor", "total_minor", "paid_minor"],
        "InvoiceLine": ["quantity", "unit_minor", "amount_minor"],
        "InvoiceTax": ["amount_minor"],
        "Payment": ["amount_minor"],
    }.items():
        for key in keys:
            assert f'"{key}": number;' in fields(name)
            assert f'"{key}_exact": string;' in fields(name)
    assert '"amount_minor": number;' in fields("PaymentInput")
    assert "_exact" not in fields("PaymentInput")
    assert '"invoices": Array<Invoice>;' in fields("BillingAccount")
    assert '"payments": Array<Payment>;' in fields("BillingAccount")
    assert '"lines": Array<InvoiceLine>;' in fields("Invoice")
    assert '"taxes": Array<InvoiceTax>;' in fields("Invoice")


def test_account_and_platform_operations_return_the_same_billing_contract():
    source = (Path(__file__).resolve().parents[1] / "apps/web-v2/src/contracts/openapi.ts").read_text(encoding="utf-8")
    for path in ("/api/billing/account", "/api/platform/organisations/{organisation_id}/billing",
                 "/api/platform/organisations/{organisation_id}/payments"):
        operation = source.split(f'"{path}": {{', 1)[1].split("\n  };", 1)[0]
        assert "response: BillingAccount" in operation
