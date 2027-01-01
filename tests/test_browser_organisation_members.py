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
    context, page = sign_in(browser, live_server, 'admin', {'width': 1440, 'height': 1500}, route='configuration/organisation')
    try:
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


def test_organisation_words_reach_people_and_undo_restores_the_previous_labels(browser, live_server, h):
    from .test_browser_person_profile import open_person, person, section

    grant_branding_editor(h)
    member = person(h)
    context, page = sign_in(browser, live_server, 'admin', route='configuration/organisation')
    try:
        level = page.get_by_label('Level', exact=True)
        expect(level).to_have_value('Rank')
        level.fill('Grade')
        page.get_by_label('Services', exact=True).fill('Work areas')
        changes = page.get_by_role('region', name='Unsaved changes')
        changes.get_by_role('button', name='Save settings', exact=True).click()
        dialog = page.get_by_role('dialog', name='Save organisation settings')
        dialog.get_by_label('Reason', exact=True).fill('Use our department terminology')
        save_dialog(dialog, 'Save settings')
        expect(changes).to_be_hidden()
        panel = open_person(page, member)
        expect(section(panel, 'Grade')).to_be_visible()
        expect(panel.get_by_role('button', name='Add grade', exact=True)).to_be_visible()
        expect(section(panel, 'Work areas')).to_be_visible()
        page.get_by_role('button', name='Undo', exact=True).click()
        expect(section(panel, 'Rank')).to_be_visible()
        expect(panel.get_by_role('button', name='Add rank', exact=True)).to_be_visible()
        expect(section(panel, 'Clinics')).to_be_visible()
    finally:
        context.close()


def test_terminology_presets_edit_only_labels_and_undo_restores_custom_words(browser, live_server, h):
    from .test_organisation_settings import save

    grant_branding_editor(h)
    save(h, settings={'term_service': 'Work area', 'term_services': 'Work areas', 'term_rank': 'Grade'})
    context, page = sign_in(browser, live_server, 'admin', route='configuration/organisation')
    try:
        preset = page.get_by_role('radiogroup', name='Terminology preset')
        clinical = preset.get_by_role('radio', name='Clinical')
        neutral = preset.get_by_role('radio', name='Neutral')
        service = page.get_by_label('Service', exact=True)
        services = page.get_by_label('Services', exact=True)
        level = page.get_by_label('Level', exact=True)
        expect(service).to_have_value('Work area')
        expect(services).to_have_value('Work areas')
        expect(level).to_have_value('Grade')
        expect(clinical).not_to_be_checked()
        expect(neutral).not_to_be_checked()
        neutral.click()
        expect(service).to_have_value('Service')
        expect(services).to_have_value('Services')
        expect(level).to_have_value('Level')
        expect(page.get_by_label('Learner', exact=True)).to_have_value('Learner')
        expect(neutral).to_be_checked()
        level.fill('Band')
        expect(neutral).not_to_be_checked()
        clinical.click()
        expect(level).to_have_value('Rank')
        expect(services).to_have_value('Clinics')
        expect(page.get_by_label('Learner', exact=True)).to_have_value('Trainee')
        assert h.get('staff', '/api/me')['terminology']['term_services'] == 'Work areas'
        page.get_by_role('region', name='Unsaved changes').get_by_role('button', name='Save settings').click()
        dialog = page.get_by_role('dialog', name='Save organisation settings')
        dialog.get_by_label('Reason', exact=True).fill('Restore clinical terminology')
        save_dialog(dialog, 'Save settings')
        expect(clinical).to_be_checked()
        assert h.get('staff', '/api/me')['terminology']['term_services'] == 'Clinics'
        page.locator('.toast').filter(has_text='Organisation settings saved.').get_by_role('button', name='Undo').click()
        expect(level).to_have_value('Grade')
        expect(services).to_have_value('Work areas')
        expect(service).to_have_value('Work area')
        expect(clinical).not_to_be_checked()
    finally:
        context.close()
