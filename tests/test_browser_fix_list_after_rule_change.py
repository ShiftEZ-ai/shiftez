"""The Fix list of an open draft names a rule that the department has changed, once, and opens the review of its changes."""
import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import FIX_ACTION_LABELS

from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_fix_list_after_rule_change import MORE, limit
from .test_todays_lists import worked

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('before,after', [(('max', 2, 'mandatory'), ('max', 3, 'mandatory')), (('min', 4, 'mandatory'), ('min', 3, 'mandatory'))],
                         ids=['a raised maximum', 'a relaxed minimum'])
def test_a_changed_rule_opens_the_review_of_department_changes(browser, live_server, h, before, after):
    rule = limit(h, *before)
    rota = worked(h, MORE)
    limit(h, *after, before=rule)
    h.lifecycle(h.detail(rota)['workspace'], 'validate')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/issues?draft={rota['id']}")
        row = page.locator('#main .fix-list > li').filter(has_text='The department has changed this rule')
        expect(row).to_have_count(1)
        row.get_by_role('button', name=FIX_ACTION_LABELS['review_changes'], exact=True).click()
        expect(page.get_by_role('dialog', name='Refresh draft baseline', exact=True)).to_be_visible()
    finally:
        context.close()


def test_advice_that_became_a_limit_is_still_a_must(browser, live_server, h):
    rule = limit(h, 'max', 2, 'high')
    rota = worked(h, MORE)
    limit(h, 'max', 2, 'mandatory', before=rule)
    h.lifecycle(h.detail(rota)['workspace'], 'validate')
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/issues?draft={rota['id']}")
        rows = page.locator('#main .fix-list > li')
        expect(rows).not_to_have_count(0)
        expect(rows.filter(has_text='The department has changed this rule')).to_have_count(0)
        expect(page.get_by_text('1 must fix').first).to_be_visible()
    finally:
        context.close()
