"""A pre-upgrade duty type gains and then explicitly drops a contractual total rate."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, save_dialog, sign_in  # noqa: F401
from .test_date_sets_api import date_set
from .test_duty_staffing_approval import current, duty_type

pytestmark = pytest.mark.browser


def test_admin_versions_mandatory_compensation(browser, live_server, h):
    duty = duty_type(h)
    dates = date_set(h)
    link = f"configuration/assignment_types?open={duty['id']}"
    admin, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, link)
        form = page.get_by_role('dialog', name='Edit duty type', exact=True)
        rate = form.get_by_label('Total rate in basis points', exact=True)
        role = form.get_by_label('Participation role', exact=True)
        scope = form.get_by_label('Date set', exact=True)
        enable = form.get_by_label('Set mandatory compensation', exact=True)
        extra = form.get_by_label('Extra cover: overtime only', exact=True)
        expect(enable).not_to_be_checked()
        extra.check()
        expect(enable).to_be_hidden()
        extra.uncheck()
        enable.check()
        for field in (rate, role, scope):
            expect(field).to_have_value('')
        scope.select_option(dates['id'])
        role.select_option('trainee')
        rate.fill('13500.5')
        form.get_by_role('button', name='Save version', exact=True).click()
        expect(rate).to_have_attribute('aria-invalid', 'true')
        rate.fill('13501')
        expect(form.get_by_text('135.01% of ordinary pay, including base pay', exact=True)).to_be_visible()
        save_dialog(form)
        saved = current(h, duty)
        assert saved['revision'] == duty['revision'] + 1
        assert saved['definition']['mandatory_compensation'] == {
            'participation': 'trainee', 'date_set_id': dates['id'], 'overtime_rate_bps': 13501}

        navigate(page, link)
        expect(scope).to_have_value(dates['id'])
        expect(role).to_have_value('trainee')
        expect(rate).to_have_value('13501')
        extra.check()
        form.get_by_role('button', name='Save version', exact=True).click()
        clear = form.get_by_label('Clear mandatory compensation', exact=True)
        expect(clear).to_have_attribute('aria-invalid', 'true')
        extra.uncheck()
        expect(clear).not_to_have_attribute('aria-invalid', 'true')
        clear.check()
        expect(rate).to_be_hidden()
        save_dialog(form)
        cleared = current(h, duty)
        assert cleared['revision'] == saved['revision'] + 1
        assert 'mandatory_compensation' not in cleared['definition']
    finally:
        admin.close()
