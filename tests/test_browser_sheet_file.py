"""A file can reuse clipboard mappings. Only an explicit Stage or Review leaves the dialog."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_bulk_sheet import CRED, ROUTE, _walk_in_staff_numbers, clinic, open_sheet, picker_choose, staff_numbers
from .test_rotation_attachments import rotation_value
from .test_score_check_parser import workbook

pytestmark = pytest.mark.browser


def choose(dialog, name, data):
    dialog.locator('input[type=file]').set_input_files({'name': name, 'mimeType': 'application/octet-stream', 'buffer': data})


def test_worksheet_requires_explicit_choice_and_reuses_clipboard_mapping(browser, live_server, h):
    _walk_in_staff_numbers(h)
    data = workbook({
        'Notes': {'A1': 'Name', 'B1': 'Name', 'A2': 'No'},
        'Permissions': {'A1': 'Cutoff', 'B1': 'Staff number', 'C1': 'Clinic',
                        'A4': '30/11/2026', 'B4': '10423', 'C4': 'Walk-in North',
                        'A7': '30/11/2026', 'B7': {'value': 10431}, 'C7': 'Walk-in North',
                        'A9': {'formula': '1+1'}, 'B9': '10431', 'C9': 'Walk-in North'},
    })
    context, page = sign_in(browser, live_server, CRED, route=ROUTE)
    try:
        main, _ = open_sheet(page)
        main.get_by_role('button', name='Paste from Excel').click()
        dialog = page.get_by_role('dialog', name='Paste from Excel')
        dialog.get_by_label('Pasted', exact=True).fill('Staff number\tClinic\tCutoff\n10423\tWalk-in North\t31/12/2026')
        cutoff = dialog.locator('select[name="Cutoff goes to"]')
        cutoff.select_option('ends_on')
        dialog.get_by_role('button', name='Remember columns').click()
        expect(dialog.get_by_role('button', name='Forget columns')).to_be_visible()
        choose(dialog, 'Book.xlsx', data)
        expect(dialog.get_by_label('Worksheet')).to_have_value('')
        expect(dialog.locator('button[type=submit]')).to_be_disabled()
        expect(cutoff).to_have_count(0)
        picker_choose(page, dialog, 'Worksheet', 'Notes')
        expect(dialog.get_by_role('alert').filter(has_text='unique text heading')).to_be_visible()
        expect(dialog.locator('button[type=submit]')).to_be_disabled()
        picker_choose(page, dialog, 'Worksheet', 'Permissions')
        expect(cutoff).to_have_value('ends_on')
        expect(dialog.get_by_role('button', name='Forget columns')).to_be_visible()
        rows = dialog.get_by_role('table', name='File rows to check')
        expect(rows.get_by_role('row').filter(has_text='7 · 10431')).to_contain_text('Format as Text')
        expect(rows.get_by_role('row').filter(has_text='9 · 10431')).to_contain_text('Formula cells')
        expect(main.locator('td.is-staged')).to_have_count(0)
        dialog.get_by_role('button', name='Stage 1 change', exact=True).press('Enter')
        expect(main.locator('td.is-staged')).to_have_count(1)
    finally:
        context.close()


def test_rotation_file_changes_and_additions_have_separate_reviews(browser, live_server, h):
    staff_numbers(h)
    saved = h.configure('rotations', rotation_value(h), role='coordinator')['record']
    clinic(h, 'West clinic')
    context, page = sign_in(browser, live_server, 'coordinator', route=ROUTE)
    try:
        main, _ = open_sheet(page, 'Rotations')
        main.get_by_role('button', name='Paste from Excel').click()
        dialog = page.get_by_role('dialog', name='Paste from Excel')
        choose(dialog, 'Changes.csv', b'Staff number,Last day\n10423,28/10/2026\n')
        expect(dialog.get_by_role('button', name='Stage 1 change', exact=True)).to_be_enabled()
        picker_choose(page, dialog, 'Mode', 'Add rows')
        expect(dialog.locator('button[type=submit]')).to_be_disabled()
        choose(dialog, 'New.tsv', b'Staff number\tCohort\tClinic\tFrom\tLast day\tMentor\n'
               b'10423\tCurrent residents\tWest clinic\t01/11/2026\t30/11/2026\t10431\n'
               b'10423\tCurrent residents\tWest clinic\t01/12/2026\t31/12/2026\t=1+1\n')
        expect(dialog.get_by_role('table', name='File rows to check')).to_contain_text('Mentor: Formula')
        expect(dialog.get_by_label('Rows are')).to_have_count(0)
        dialog.get_by_role('button', name='Review 1 new row', exact=True).click()
        panel = page.locator('.dock-panel.bulk-panel')
        expect(panel.locator('.bulk-sum')).to_contain_text('1 ready')
        expect(panel).to_contain_text('West clinic')
        expect(panel).to_contain_text('30 Nov 2026')
        assert [(r['id'], r['revision']) for r in h.get('coordinator', '/api/catalogues')['rotations']] == [
            (saved['id'], saved['revision'])]
    finally:
        context.close()
