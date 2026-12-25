"""Organisation details › Members: an organisation-wide admin gives a role in another department, sees it, and Undo takes it back."""
import pytest
from playwright.sync_api import expect

from .conftest import grant_branding_editor
from .test_browser import browser, live_server, navigate, save_dialog, sign_in  # noqa: F401
from .test_department_create import name_test_administrators, payload, token

pytestmark = pytest.mark.browser


def test_give_and_undo_a_role_in_another_department(browser, live_server, h):  # noqa: F811
    name_test_administrators(h)
    value = payload(h, name='Second department (test)', first_admin_identity_id=h.seed['identities']['coordinator'])
    sibling = h.command('operator', 'department.create', value, expected_fingerprint=token(h, value))['department']
    grant_branding_editor(h)
    staff = h.seed['identities']['staff']
    roles = lambda: {(role['department_id'], role['role']) for row in h.get('admin', '/api/organisation/members')['members']
                     if row['id'] == staff for role in row['roles']}
    name = next(row['name'] for row in h.get('admin', '/api/organisation/members')['members'] if row['id'] == staff)
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1500})
    try:
        navigate(page, 'configuration/organisation')
        page.get_by_label('Organisation name', exact=True).fill('Unsaved synthetic name')
        row = page.get_by_role('region', name='Members', exact=True).locator(f'[data-row="{staff}"]')
        row.get_by_role('button', name='More').click()
        page.get_by_role('menuitem', name='Give a role').click()
        dialog = page.get_by_role('dialog', name='Give a role to ' + name)
        dialog.get_by_label('Department', exact=True).select_option(sibling['id'])
        dialog.get_by_label('Role', exact=True).select_option('coordinator')
        dialog.get_by_label('Reason', exact=True).fill('Covers the second department')
        save_dialog(dialog, 'Give role')
        expect(row).to_contain_text(f"Coordinator · {sibling['name']}")
        assert (sibling['id'], 'coordinator') in roles()
        expect(page.get_by_label('Organisation name', exact=True)).to_have_value('Unsaved synthetic name')  # only the lists were drawn again
        page.get_by_role('button', name='Undo', exact=True).click()
        expect(row).not_to_contain_text(f"Coordinator · {sibling['name']}")
        assert (sibling['id'], 'coordinator') not in roles()
        expect(page.get_by_label('Organisation name', exact=True)).to_have_value('Unsaved synthetic name')
    finally:
        context.close()
