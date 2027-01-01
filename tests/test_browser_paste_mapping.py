"""Personal and department layouts suggest fields in another paste without staging rows."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_bulk_sheet import CRED, ROUTE, _walk_in_staff_numbers, open_sheet

pytestmark = pytest.mark.browser


def test_remember_correct_and_forget_personal_paste_columns(browser, live_server, h):
    _walk_in_staff_numbers(h)
    context, page = sign_in(browser, live_server, CRED, route=ROUTE)
    try:
        main, _ = open_sheet(page)
        paste = main.get_by_role('button', name='Paste from Excel')
        dialog = page.get_by_role('dialog', name='Paste from Excel')
        text = dialog.get_by_label('Pasted', exact=True)
        destination = dialog.locator('select[name="Cutoff goes to"]')
        stage = dialog.get_by_role('button', name='Stage 1 change', exact=True)
        forget = dialog.get_by_role('button', name='Forget columns')
        paste.click()
        text.fill('Staff number\tClinic\tCutoff\n10423\tWalk-in North\t31/12/2026')
        expect(destination).to_have_value('')
        destination.select_option('ends_on')
        expect(stage).to_be_enabled()
        dialog.get_by_role('button', name='Remember columns').click()
        expect(forget).to_be_visible()
        expect(main.locator('td.is-staged')).to_have_count(0)
        stage.click()
        expect(dialog).to_be_hidden()
        expect(main.locator('td.is-staged')).to_have_count(1)

        paste.click()
        text.fill('Cutoff\tStaff number\tClinic\n30/11/2026\t10431\tWalk-in North\n30/11/2026\t10999\tWalk-in North')
        expect(forget).to_be_visible()
        expect(destination).to_have_value('ends_on')
        expect(dialog.locator('.matrix-summary')).to_contain_text('1 not found')
        expect(stage).to_be_enabled()
        expect(main.locator('td.is-staged')).to_have_count(1)
        destination.select_option('starts_on')
        expect(dialog.get_by_role('button', name='Update saved columns')).to_be_visible()
        forget.click()
        expect(forget).to_have_count(0)
        text.fill('Staff number\tClinic\tCutoff\n10431\tWalk-in North\t31/12/2026')
        expect(destination).to_have_value('')
        expect(dialog.locator('button[type=submit]')).to_be_disabled()
        expect(main.locator('td.is-staged')).to_have_count(1)
    finally:
        context.close()


@pytest.mark.parametrize('space_freed', [False, True])
def test_full_layout_list_needs_confirmation_before_replacing_anything(browser, live_server, h, space_freed):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.table_views import LIMIT
    from .test_paste_mapping import mapping

    _walk_in_staff_numbers(h)
    key = 'paste-change-eligibilities'
    payload = mapping(h.get(CRED, '/api/me')['roles'])
    with transaction(h.app.state.engine, write=True) as db:
        for i in range(LIMIT):
            db.add(m.TableView(department_id=h.seed['department_id'], owner_id=h.seed['identities'][CRED],
                               **{**payload, 'name': f'{i:064x}', 'table_key': key}))
    path = '/api/table-views?table=' + key
    before = h.get(CRED, path)['views']
    context, page = sign_in(browser, live_server, CRED, route=ROUTE)
    try:
        main, _ = open_sheet(page)
        main.get_by_role('button', name='Paste from Excel').click()
        dialog = page.get_by_role('dialog', name='Paste from Excel')
        dialog.get_by_label('Pasted', exact=True).fill('Staff number\tClinic\tLast day\n10423\tWalk-in North\t31/12/2026')
        dialog.get_by_role('button', name='Remember columns').click()
        dialog.get_by_role('button', name='Replace oldest layout').click()
        confirm = dialog.get_by_role('button', name='Confirm replacement?')
        expect(confirm).to_be_visible()
        assert h.get(CRED, path)['views'] == before
        if space_freed:
            h.command(CRED, 'table_view.delete', {}, before[0]['id'], before[0]['revision'])
        confirm.click()
        if space_freed:
            remember = dialog.get_by_role('button', name='Remember columns')
            expect(remember).to_be_enabled()
            expect(dialog.get_by_role('button', name='Replace oldest layout')).to_have_count(0)
            assert len(h.get(CRED, path)['views']) == LIMIT - 1
            remember.click()
        expect(dialog.get_by_role('button', name='Forget columns')).to_be_visible()
        after = h.get(CRED, path)['views']
        assert len(after) == len(before) == LIMIT
        assert len({v['id'] for v in before} - {v['id'] for v in after}) == 1
        expect(main.locator('td.is-staged')).to_have_count(0)
    finally:
        context.close()


def test_department_columns_reopen_for_peer_only_after_explicit_share(browser, live_server, h):
    from .test_paste_mapping import grant
    _walk_in_staff_numbers(h)
    grant(h, CRED, 'coordinator')
    grant(h, 'coordinator', CRED)
    for role in (CRED, 'coordinator'):
        context, page = sign_in(browser, live_server, role, route=ROUTE)
        try:
            main, _ = open_sheet(page)
            main.get_by_role('button', name='Paste from Excel').click()
            dialog = page.get_by_role('dialog', name='Paste from Excel')
            text = dialog.get_by_label('Pasted', exact=True)
            destination = dialog.locator('select[name="Cutoff goes to"]')
            remove = dialog.get_by_role('button', name='Remove department columns', exact=True)
            if role == CRED:
                text.fill('Staff number\tClinic\tCutoff\n10423\tWalk-in North\t31/12/2026')
                expect(destination).to_have_value('')
                destination.select_option('ends_on')
                dialog.get_by_role('button', name='Share columns with department', exact=True).click()
                expect(remove).to_have_count(0)
                dialog.get_by_role('button', name='Share with colleagues with the same roles and fields?').click()
                expect(remove).to_be_visible()
                expect(dialog.get_by_role('button', name='Forget columns')).to_have_count(0)
            else:
                text.fill('Cutoff\tStaff number\tClinic\n30/11/2026\t10431\tWalk-in North')
                expect(remove).to_be_visible()
                expect(destination).to_have_value('ends_on')
                expect(dialog.get_by_role('button', name='Stage 1 change', exact=True)).to_be_enabled()
                destination.select_option('starts_on')
                dialog.get_by_role('button', name='Update department columns', exact=True).click()
                dialog.get_by_role('button', name='Replace for department?').click()
                expect(dialog.get_by_role('button', name='Update department columns')).to_have_count(0)
                text.fill('Staff number\tClinic\tCutoff\n10423\tWalk-in North\t15/10/2026')
                expect(destination).to_have_value('starts_on')
                remove.click()
                dialog.get_by_role('button', name='Confirm removal?').click()
                expect(remove).to_have_count(0)
                text.fill('Cutoff\tClinic\tStaff number\n15/10/2026\tWalk-in North\t10431')
                expect(destination).to_have_value('')
                expect(dialog.locator('button[type=submit]')).to_be_disabled()
            expect(main.locator('td.is-staged')).to_have_count(0)
        finally:
            context.close()


def test_admin_reclaims_inaccessible_department_slot_only_after_warning(browser, live_server, h, monkeypatch):
    from apps.api.services import table_views
    from .test_paste_mapping import department, grant

    _walk_in_staff_numbers(h)
    monkeypatch.setattr(table_views, 'DEPARTMENT_LIMIT', 1)
    grant(h, CRED, 'admin')
    key = 'paste-change-eligibilities'
    path = '/api/table-views?table=' + key
    old = department(h.get('coordinator', '/api/me'), table=key)
    view = h.command('coordinator', 'table_view.create', old)['view']
    context, page = sign_in(browser, live_server, CRED, route=ROUTE)
    try:
        main, _ = open_sheet(page)
        main.get_by_role('button', name='Paste from Excel').click()
        dialog = page.get_by_role('dialog', name='Paste from Excel')
        dialog.get_by_label('Pasted', exact=True).fill('Staff number\tClinic\tLast day\n10423\tWalk-in North\t31/12/2026')
        dialog.get_by_role('button', name='Share columns with department', exact=True).click()
        dialog.get_by_role('button', name='Share with colleagues with the same roles and fields?').click()
        expect(dialog).to_contain_text('This cannot be undone.')
        dialog.get_by_role('button', name='Replace oldest department layout').click()
        assert h.get('coordinator', path)['views'] == [view]
        dialog.get_by_role('button', name='Confirm replacement?').click()
        expect(dialog.get_by_role('button', name='Remove department columns')).to_be_visible()
        assert not h.get('coordinator', path)['views']
        expect(main.locator('td.is-staged')).to_have_count(0)
    finally:
        context.close()
