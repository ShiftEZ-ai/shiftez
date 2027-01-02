"""The billing page in a browser: an invoice opens beside the list and prints alone."""
import re

import pytest
from playwright.sync_api import expect

from .test_billing_invoices import account, set_up
from .test_billing_plans import PLAN, choose, save_plan
from .test_browser import PAGE_LOAD_MS, browser, live_server, save_dialog, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def test_plan_edits_and_undo_keep_period_quotas(h, browser, live_server):  # noqa: F811
    limits = {**PLAN['limits'], 'solver_jobs': 17, 'ai_jobs': None, 'api_jobs': 103}
    plan = save_plan(h, limits=limits)
    context, page = sign_in(browser, live_server, 'operator', route='configuration/plans')
    try:
        edit = page.get_by_role('button', name='Edit ' + plan['name'], exact=True)
        form = page.get_by_role('dialog', name='Edit ' + plan['name'])

        def save(previous, expected_limits):
            form.get_by_label('Reason').fill('Synthetic update')
            with page.expect_request(lambda r: r.url.endswith('/api/commands')
                                     and r.post_data_json['kind'] == 'billing.plan.save') as sent:
                save_dialog(form, 'Save plan')
            command = sent.value.post_data_json
            assert command['target_id'] == plan['id']
            assert command['expected_revision'] == previous['revision']
            assert command['payload'] == {**PLAN, 'description': 'Revised', 'limits': expected_limits, 'reason': 'Synthetic update'}
            [saved] = h.get('operator', '/api/billing/plans')['plans']
            assert saved == {**previous, 'revision': previous['revision'] + 1, 'description': 'Revised', 'limits': expected_limits}
            return saved

        edit.click()
        form.get_by_label('Description').fill('Revised')
        revised = save(plan, limits)
        page.reload(wait_until='domcontentloaded')
        edit.click(timeout=PAGE_LOAD_MS)
        expect(form.get_by_label('Description')).to_have_value('Revised')
        form.get_by_label('Most active people').fill('65')
        form.get_by_label('Most departments').clear()
        changed = save(revised, {**limits, 'people': 65, 'departments': None})
        page.locator('#toast-tray .toast').filter(has_text='Plan saved.').get_by_role('button', name='Undo').click()
        expect(page.get_by_text('Undone. The previous values are back.')).to_be_visible()
        assert h.get('operator', '/api/billing/plans')['plans'] == [{**revised, 'revision': changed['revision'] + 1}]
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(390, 'light'), (320, 'dark')])
def test_phone_billing_keeps_prices_limits_and_actions_in_reach(h, browser, live_server, width, scheme):  # noqa: F811
    set_up(h)
    choose(h, save_plan(h))
    save_plan(h, name='Annual', interval='year', limits={'people': 2500, 'departments': None})
    total = account(h)['invoices'][0]['total_minor']
    context, page = sign_in(browser, live_server, 'billing', {'width': width, 'height': 844},
                            phone_notice=True, has_touch=True, color_scheme=scheme)
    try:
        billing = page.locator('.billing')
        end = billing.get_by_role('button', name='End plan')
        expect(end).to_be_visible(timeout=PAGE_LOAD_MS)
        assert billing.get_by_text('End plan', exact=True).bounding_box()['width'] > 44
        view = billing.get_by_role('button', name='View invoice SYN-000001')
        expect(view).to_have_text('View invoice')
        plan = billing.get_by_role('article').filter(has_text='Synthetic plan')
        expect(plan.locator('dt')).to_have_text(['Plan', 'Price', 'Active people', 'Departments'])
        expect(plan.locator('dd').first).to_contain_text('Synthetic plan')
        expect(plan.locator('dd:not(:first-of-type)')).to_have_text(['SAR 500.00 a month + SAR 15.00 for each active person', '50', '5'])
        annual = billing.get_by_role('article').filter(has_text='Annual')
        expect(annual.locator('dd:not(:first-of-type)')).to_have_text(['SAR 500.00 a year + SAR 15.00 for each active person', '2,500', 'No limit'])
        invoice = billing.get_by_role('article').filter(has_text='SYN-000001')
        expect(invoice.locator('dt', has_text='Total').locator('+ dd')).to_have_text(f'SAR {total / 100:,.2f}')
        assert billing.locator('button:visible').evaluate_all("""buttons => buttons.every(b => {
            const r = b.getBoundingClientRect();
            return r.width >= 44 && r.height >= 44 && r.left >= 0 && r.right <= innerWidth;
        })""")
        assert billing.evaluate('root => [root, ...root.querySelectorAll("article,dd,.table-scroll")].every(e => e.scrollWidth <= e.clientWidth)')
        end.tap()
        expect(page.get_by_role('dialog', name='End the plan')).to_be_visible()
        page.keyboard.press('Escape')
        view.tap()
        expect(page.get_by_text('Synthetic seller')).to_be_visible()
        sheet = page.locator('.invoice')
        expect(sheet.locator('dt', has_text=re.compile('^Total$')).locator('+ dd')).to_have_text(f'SAR {total / 100:,.2f}')
        assert sheet.evaluate('e => e.scrollWidth <= e.clientWidth')
        page.evaluate("""() => {
            window.print = () => {
                window.printedTotal = document.querySelector('#export-print table tfoot .invoice-total td:last-child')?.textContent;
            };
        }""")
        page.get_by_role('button', name='Print or save as PDF').tap()
        assert page.evaluate('window.printedTotal') == f'SAR {total / 100:,.2f}'
        page.evaluate("window.dispatchEvent(new Event('afterprint'))")
        expect(page.locator('#export-print')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('width', [1280, 320])
def test_cheaper_plan_shows_full_price_then_invoices_a_credit(h, browser, live_server, width):  # noqa: F811
    from .test_billing_invoices import age
    set_up(h)
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 10)
    save_plan(h, name='Smaller', price_minor=10000, person_price_minor=0)
    context, page = sign_in(browser, live_server, 'billing', {'width': width, 'height': 844},
                            phone_notice=True, has_touch=width == 320)
    try:
        page.get_by_role('button', name='Choose Smaller').click(timeout=PAGE_LOAD_MS)
        dialog = page.get_by_role('dialog', name='Choose Smaller')
        expect(dialog.get_by_text('SAR 100.00 per full month before tax', exact=True)).to_be_visible()
        expect(dialog.get_by_text('Today', exact=True)).to_be_visible()
        expect(dialog.get_by_text('unused days on your previous plan')).to_be_visible()
        expect(dialog).to_contain_text('total may be a credit')
        expect(dialog.get_by_text('Estimated invoice credit', exact=True)).to_be_visible()
        expect(dialog).to_contain_text('excludes your existing balance')
        expect(dialog).not_to_contain_text('Proration preview')
        assert re.findall(r'SAR [\d,.]+', dialog.locator('dl').first.inner_text()) == ['SAR 100.00', 'SAR 100.00']
        estimate = dialog.locator('dl').last.evaluate(
            "dl => Object.fromEntries([...dl.querySelectorAll('dt')].map(dt => [dt.textContent, dt.nextElementSibling.textContent]))"
        )
        assert estimate['As of'].endswith(' UTC')
        assert dialog.evaluate('d => [d, ...d.querySelectorAll(".dialog-body, dd")].every(e => e.scrollWidth <= e.clientWidth)')
        dialog.get_by_role('button', name='Choose plan').click()
        page.get_by_role('button', name='View invoice SYN-000002').click()
        invoice = page.locator('.invoice')
        expect(invoice).to_contain_text('unused days of invoice SYN-000001')
        issued = account(h)['invoices'][0]
        assert issued['status'] == 'credit' and issued['tax_minor'] < 0
        assert estimate['Charges'] == 'SAR 100.00'
        assert estimate['Unused credit'] == f"SAR {-issued['lines'][-1]['amount_minor'] / 100:,.2f}"
        assert estimate['Tax'] == f"-SAR {-issued['tax_minor'] / 100:,.2f}"
        total = estimate['Estimated invoice credit']
        assert total == f"-SAR {-issued['total_minor'] / 100:,.2f}"
        expect(invoice.get_by_text(total, exact=True)).to_be_visible()
    finally:
        context.close()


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


def test_who_pauses_an_organisation_says_whether_those_days_are_billed(h, browser, live_server):  # noqa: F811
    """The form starts with what the invoice settings say."""
    from .api_command_cases import with_accounts
    from .test_platform_organisations import post, value
    set_up(h, bill_paused=True)
    post(with_accounts(h), body=value())
    context, page = sign_in(browser, live_server, 'operator')
    try:
        page.goto(live_server + '/#console/organisations')
        page.get_by_role('button', name=value()['name'], exact=True).click(timeout=PAGE_LOAD_MS)
        page.get_by_role('button', name='Pause', exact=True).click()
        form = page.get_by_role('dialog', name=re.compile('^Pause'))
        choice = form.get_by_role('checkbox', name='Bill it for the days it is paused')
        expect(choice).to_be_checked()
        choice.uncheck()
        form.get_by_label('Reason').fill('Synthetic pause')
        form.get_by_role('button', name='Pause', exact=True).click()
        expect(page.locator('.dock-panel dt', has_text='Paused days').locator('+ dd')).to_have_text('Not billed')
    finally:
        context.close()
