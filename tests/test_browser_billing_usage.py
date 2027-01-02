"""Plan & billing asks the real service for organisation job totals only when opened."""
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from apps.api.db import transaction
from packages.domain.time import now

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_organisation_usage import SECRET, add_job

pytestmark = pytest.mark.browser
USAGE = '/api/billing/usage'


@pytest.mark.parametrize('width', [1280, 320])
def test_billing_job_usage_on_demand(h, browser, live_server, width):  # noqa: F811
    with transaction(h.app.state.engine, write=True) as db:
        args = (db, h.seed['department_id'], h.seed['identities']['admin'])
        add_job(*args, 'succeeded', 1, created_at=now(), started=3)
        add_job(*args, 'failed', 2, kind='validation', created_at=now())
    phone = width == 320
    context, page = sign_in(browser, live_server, 'billing', {'width': width, 'height': 844},
                            phone_notice=phone, has_touch=phone)
    try:
        seen = []
        page.on('request', lambda request: seen.append(urlsplit(request.url).path))
        page.reload()
        billing = page.locator('.billing')
        toggle = billing.get_by_role('button', name='Job usage', exact=True)
        expect(toggle).to_have_attribute('aria-expanded', 'false')
        assert USAGE not in seen
        monthly = billing.locator('.plan-use', has_text='Auto-schedule runs this month')
        expect(monthly.locator('strong')).to_have_text('1')
        with page.expect_response(live_server + USAGE) as response:
            if phone:
                toggle.tap()
            else:
                toggle.press('Enter')
        assert response.value.ok and response.value.json()['pagination']['total'] == 2
        panel = billing.get_by_role('region', name='Job usage', exact=True)
        expect(panel.locator('dt', has_text='Jobs this period').locator('+ dd')).to_have_text('2')
        expect(panel.get_by_role('heading')).to_contain_text('1 retry')
        expect(panel.get_by_text('1 succeeded', exact=True)).to_be_visible()
        expect(panel.get_by_text('1 failed', exact=True)).to_be_visible()
        expect(panel.locator('dt', has_text='Queue time').locator('+ dd')).to_contain_text('1 unknown')
        expect(panel).not_to_contain_text(SECRET)
        assert seen.count(USAGE) == 1
        assert billing.evaluate('e => e.scrollWidth <= e.clientWidth')
        toggle.click()
        expect(panel).to_be_hidden()
        expect(billing.get_by_role('button', name='Billing details')).to_be_visible()
    finally:
        context.close()


def test_staff_cannot_open_job_usage(browser, live_server):  # noqa: F811
    context, page = sign_in(browser, live_server, 'staff')
    try:
        page.goto(live_server + '/#configuration/plan-and-billing')
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
        denied = context.request.get(live_server + USAGE)
        assert denied.status == 403 and denied.json()['error']['code'] == 'FORBIDDEN'
        expect(page.get_by_role('button', name='Job usage', exact=True)).to_have_count(0)
    finally:
        context.close()
