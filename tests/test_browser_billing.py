"""The billing page in a browser: an invoice opens beside the list and prints alone."""
import re

import pytest
from playwright.sync_api import expect

from .test_billing_invoices import set_up
from .test_billing_plans import choose, save_plan
from .test_browser import PAGE_LOAD_MS, browser, live_server, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_an_invoice_opens_beside_the_list_and_prints_alone(h, browser, live_server):  # noqa: F811
    set_up(h)
    choose(h, save_plan(h))
    context, page = sign_in(browser, live_server, 'billing')
    try:
        page.goto(live_server + '/#configuration/billing')
        page.get_by_role('button', name='View invoice SYN-000001').click(timeout=PAGE_LOAD_MS)
        panel = page.get_by_role('region', name='Invoice SYN-000001')
        expect(panel.get_by_text('Synthetic seller')).to_be_visible()
        expect(panel.get_by_role('row', name=re.compile('^Total'))).to_be_visible()
        page.evaluate("()=>{window.print=()=>{window.printed=document.querySelector('#export-print').innerText;};}")
        panel.get_by_role('button', name='Print or save as PDF').click()
        assert 'Invoice SYN-000001' in page.evaluate('window.printed')
        page.evaluate("window.dispatchEvent(new Event('afterprint'))")
        expect(page.locator('#export-print')).to_have_count(0)
        expect(panel).to_be_visible()
    finally:
        context.close()


def test_a_developer_records_a_payment_beside_the_organisation(h, browser, live_server):  # noqa: F811
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, person_price_minor=0))
    context, page = sign_in(browser, live_server, 'operator')
    try:
        page.goto(live_server + '/#console/organisations')
        page.get_by_role('button', name=h.get('operator', '/api/me')['organisation']['name'], exact=True).click(timeout=PAGE_LOAD_MS)
        page.get_by_role('button', name='Record payment').click()
        form = page.get_by_role('dialog', name='Record payment')
        form.get_by_label('Bank reference').fill('SYNTHETIC-1')
        form.get_by_label('Reason').fill('Synthetic transfer')
        form.get_by_role('button', name='Record payment').click()
        expect(page.get_by_role('cell', name='SYNTHETIC-1')).to_be_visible()
        expect(page.get_by_role('row', name=re.compile('SYN-000001'))).to_contain_text('Paid')
    finally:
        context.close()
