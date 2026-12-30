"""Real-browser organisation governance journey against the migrated test database."""
import pytest
from playwright.sync_api import expect
from datetime import date

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .governance_support import identity
from .test_browser import browser, live_server, sign_in, save_dialog  # noqa: F401

pytestmark = pytest.mark.browser


def _propose_floor(page, name, kind, amount):
    page.get_by_role('button', name='+ Propose floor', exact=True).click()
    dialog = page.get_by_role('dialog', name='Propose compliance floor', exact=True)
    dialog.get_by_label('Name', exact=True).fill(name)
    dialog.locator('select[name="kind"]').select_option(kind)
    dialog.locator('input[name="amount"]').fill(str(amount))
    save_dialog(dialog, 'Propose')
    return dialog


def test_org_admin_governance_floor_and_blueprint_lifecycle(browser, live_server, h):
    # The seeded admin is the proposer. A separate installation admin proves independent approval.
    approver = 'governance-approver'
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=h.seed['department_id'],
                             role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    identity(h, approver, ['admin', 'installation_admin'])
    first_context, first = sign_in(browser, live_server, 'admin', route='configuration/organisation')
    second_context = None
    try:
        _propose_floor(first, 'Browser minimum rest', 'min_rest', 11)
        first.get_by_role('tab', name='Proposed', exact=True).click()
        proposed_tab = first.get_by_role('tab', name='Proposed', exact=True)
        expect(proposed_tab).to_have_attribute('aria-selected', 'true')
        expect(first.get_by_text('Awaiting another org admin', exact=True)).to_be_visible()

        second_context, second = sign_in(browser, live_server, approver,
                                        credentials=(approver, 'obviously-fake-test-password-123!'), route='configuration/organisation')
        second.get_by_role('tab', name='Proposed', exact=True).click()
        second.get_by_role('button', name='Approve & activate', exact=True).click()
        confirmation = second.get_by_role('dialog', name='Activate compliance floor', exact=True)
        save_dialog(confirmation, 'Activation')
        second.get_by_role('tab', name='Active', exact=True).click()
        expect(second.get_by_text('Browser minimum rest', exact=True)).to_be_visible()
        second.get_by_role('button', name='Retire', exact=True).click()
        save_dialog(second.get_by_role('dialog', name='Retire compliance floor', exact=True), 'Retirement')
        second.get_by_role('tab', name='Retired', exact=True).click()
        expect(second.get_by_role('button', name='Restore', exact=True)).to_be_visible()
        second.get_by_role('button', name='Restore', exact=True).click()
        save_dialog(second.get_by_role('dialog', name='Restore compliance floor', exact=True), 'Restoration')

        first.get_by_role('button', name='+ New blueprint', exact=True).click()
        blueprint = first.get_by_role('dialog', name='New policy blueprint', exact=True)
        blueprint.get_by_label('Name', exact=True).fill('Browser rest blueprint')
        blueprint.get_by_label('Primary value', exact=True).fill('12')
        save_dialog(blueprint, 'Save')
        first.get_by_role('tab', name='Draft', exact=True).click()
        row = first.locator('.gov-row').filter(has_text='Browser rest blueprint')
        row.get_by_role('button', name='Edit', exact=True).click()
        edit = first.get_by_role('dialog', name='Revise policy blueprint', exact=True)
        expect(edit.get_by_label('Primary value', exact=True)).to_have_value('12')
        edit.get_by_label('Primary value', exact=True).fill('13')
        save_dialog(edit, 'Save')
        row.get_by_role('button', name='Publish', exact=True).click()
        save_dialog(first.get_by_role('dialog', name='Publish policy blueprint', exact=True), 'Publication')
        first.get_by_role('tab', name='Published', exact=True).click()
        published = first.locator('.gov-row').filter(has_text='Browser rest blueprint')
        # Editing a draft is a revisioned update, so the first published content is v2.
        expect(published).to_contain_text('v2 · #')
        published.get_by_role('button', name='New revision', exact=True).click()
        revision = first.get_by_role('dialog', name='Revise policy blueprint', exact=True)
        revision.get_by_label('Primary value', exact=True).fill('14')
        save_dialog(revision, 'Save')
        expect(first.get_by_text('Blueprint revision saved', exact=True)).to_be_hidden(timeout=10000)
        first.get_by_role('tab', name='Draft', exact=True).click()
        first.locator('.gov-row').filter(has_text='Browser rest blueprint').get_by_role('button', name='Publish', exact=True).click()
        save_dialog(first.get_by_role('dialog', name='Publish policy blueprint', exact=True), 'Publication')
        first.get_by_role('tab', name='Published', exact=True).click()
        expect(first.locator('.gov-row').filter(has_text='Browser rest blueprint')).to_contain_text('v3 · #')
        first.locator('.gov-row').filter(has_text='Browser rest blueprint').get_by_role('button', name='Archive', exact=True).click()
        save_dialog(first.get_by_role('dialog', name='Archive policy blueprint', exact=True), 'Archive')
        first.get_by_role('tab', name='Archived', exact=True).click()
        expect(first.locator('.gov-row').filter(has_text='Browser rest blueprint')).to_be_visible()
    finally:
        if second_context is not None:
            second_context.close()
        first_context.close()
