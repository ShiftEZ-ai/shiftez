"""A mixed duty-type edit is proposed from Configuration and activated from Rules."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_date_sets_api import date_set
from .test_duty_staffing_approval import current, definition, duty_type
from .test_mandatory_compensation import contract

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}


@pytest.mark.parametrize('viewport', [None, PHONE], ids=['desktop', 'phone'])
def test_duty_staffing_proposal_and_independent_review(browser, live_server, h, viewport):
    terms = contract(date_set(h), 14251)
    duty = duty_type(h, definition={**definition(), 'mandatory_compensation': terms})
    original_name = duty['name']
    proposed_name = 'Revised staffing review duty'
    reason = 'Revise the synthetic staffing plan'
    link = f"configuration/assignment_types?open={duty['id']}"
    admin, page = sign_in(browser, live_server, 'admin', viewport)
    try:
        navigate(page, link)
        form = page.get_by_role('dialog', name='Edit duty type', exact=True)
        form.get_by_label('Name', exact=True).fill(proposed_name)
        form.get_by_label('Minimum staff', exact=True).fill('1')
        form.get_by_label('Clear mandatory compensation', exact=True).check()
        form.get_by_label('Change reason', exact=True).fill(reason)
        form.get_by_role('button', name='Preview impact', exact=True).click()
        expect(form.get_by_text('This change reduces a staffing limit.', exact=False)).to_be_visible(timeout=20000)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and r.request.post_data_json['kind'] == 'catalogue.update') as saved:
            form.get_by_role('button', name='Save version', exact=True).click()
        assert 'expected_fingerprint' not in saved.value.request.post_data_json
        assert saved.value.json()['staffing_proposal']['source_revision'] == duty['revision']
        expect(form).not_to_be_visible()
        assert current(h, duty)['definition']['requirements'][0]['minimum'] == 2

        navigate(page, link)
        expect(form.get_by_text('Waiting for staffing approval', exact=True)).to_be_visible()
        expect(form.get_by_text(reason, exact=True)).to_be_visible()
        expect(form.get_by_label('Name', exact=True)).to_have_value(original_name)
        expect(form.get_by_label('Minimum staff', exact=True)).to_have_value('2')
        expect(form.get_by_label('Total rate in basis points', exact=True)).to_have_value('14251')
    finally:
        admin.close()

    reviewer, page = sign_in(browser, live_server, 'approver', viewport)
    try:
        navigate(page, 'rules')
        flagged = h.get('approver', '/api/me')['department']['display_settings'].get('rule_catalogue')
        if flagged:
            page.get_by_role('button', name=re.compile('^More rule actions')).click()
            page.get_by_role('menuitem', name='Duty staffing approvals', exact=True).click()
        else:
            page.get_by_role('button', name='Duty staffing approvals', exact=True).click()
        page.get_by_role('button', name=f'Review {original_name}', exact=True).click()
        review = page.get_by_role('dialog', name=f'Review staffing for {original_name}', exact=True)
        expect(review).to_contain_text(reason)
        expect(review.get_by_role('cell', name=proposed_name, exact=True)).to_be_visible()
        expect(review.get_by_text('Minimum 1, maximum 5', exact=False)).to_be_visible()
        change = review.get_by_role('row').filter(has_text='Mandatory compensation')
        expect(change).to_contain_text('Public holidays · Staff member · 14251 basis points · 142.51% of ordinary pay')
        expect(change.get_by_role('cell', name='None', exact=True)).to_be_visible()
        review.get_by_label('Decision', exact=True).select_option('activate')
        review.get_by_label('Decision reason', exact=True).fill('Approved the synthetic change')
        review.get_by_role('button', name='Save decision', exact=True).click()
        expect(review).not_to_be_visible()
        approved = current(h, duty)
        assert approved['name'] == proposed_name
        assert approved['definition']['requirements'][0]['minimum'] == 1
        assert 'mandatory_compensation' not in approved['definition']
    finally:
        reviewer.close()
