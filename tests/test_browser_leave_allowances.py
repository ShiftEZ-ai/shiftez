"""Newer leave settings must keep their scope when the admin's catalogues lag behind."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server  # noqa: F401
from .test_browser import open_config, restart_app, route_fetch, save_dialog, sign_in
from .test_leave_balances import configure

pytestmark = pytest.mark.browser


@pytest.mark.parametrize(('catalogue', 'key', 'label', 'unavailable'), [
    ('people', 'person_id', 'Person', 'Unavailable person'),
    ('leave_types', 'leave_type_id', 'Leave type', 'Unavailable leave type'),
])
def test_change_carry_over_with_an_unlisted_allowance_choice(
    browser, live_server, h, catalogue, key, label, unavailable,
):
    path = '/api/leave-balance-settings'
    start = h.get('admin', path)['default_starts_on_min']
    individual = {'person_id': h.seed['people'][0], 'starts_on': start, 'days': 10}
    configure(h, 15, overrides=[individual])
    before = h.get('admin', path)
    default, override = before['configuration']['allowances']
    missing = override[key]

    # Only the list is stale. Read and write the real settings, including the revision.
    def older_list(route):
        response = route_fetch(route)
        data = response.json()
        if catalogue in data and isinstance(data[catalogue], list):
            data[catalogue] = [row for row in data[catalogue] if row['id'] != missing]
        route.fulfill(response=response, json=data)

    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.route('**/api/catalogues?*', older_list)
        restart_app(page)
        open_config(page, 'Leave types')
        edit = page.get_by_role('button', name='Leave allowances', exact=True)
        edit.click()
        dialog = page.get_by_role('dialog', name='Leave allowances')
        closed = dialog.get_by_role('group', name='Allowance for closed leave years')
        expect(closed.get_by_label('Person', exact=True)).to_be_disabled()
        rows = dialog.get_by_role('group', name='Allowance', exact=True)
        choice = rows.first.get_by_label(label, exact=True)
        expect(choice).to_have_value(missing)
        expect(choice.locator('option:checked')).to_have_text(unavailable)
        expect(choice.locator('option:checked')).to_be_disabled()
        dialog.get_by_role('button', name='Add allowance', exact=True).click()
        added = rows.nth(1)
        new_choice = added.get_by_label(label, exact=True)
        expect(new_choice).to_be_visible()
        expect(new_choice.locator(f'option[value="{missing}"]')).to_have_count(0)
        added.get_by_role('button', name='Remove allowance', exact=True).click()

        dialog.get_by_label('Maximum carry-over days', exact=True).fill('2')
        dialog.get_by_label('Reason', exact=True).fill('Change carry-over only')
        save_dialog(dialog, 'Save allowances')
        saved = h.get('admin', path)
        assert saved['revision'] == before['revision'] + 1
        assert saved['configuration'] == {
            **before['configuration'], 'carry_over_days': 2,
        }

        edit.click()
        if catalogue == 'people':
            choice.select_option(label='Everyone')
            expected = [default, {**override, 'person_id': None}]
        else:
            rows.get_by_role('button', name='Remove allowance', exact=True).click()
            expected = [default]
        dialog.get_by_label('Reason', exact=True).fill('Update the dated allowance')
        save_dialog(dialog, 'Save allowances')
        assert h.get('admin', path)['configuration']['allowances'] == expected
    finally:
        context.close()
