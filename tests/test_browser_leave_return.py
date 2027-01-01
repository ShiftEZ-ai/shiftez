"""Classic Bulk editor, workbook to mixed leave preview, explicit confirmation and Undo."""
import re

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_bulk_sheet import ROUTE, active_leave, open_sheet
from .test_leave_return import ROLE, SECRET, example
from .test_score_check_parser import workbook


@pytest.mark.browser
def test_leave_changes_from_excel_preview_and_undo(browser, live_server, h):
    values, first, line, _ = example(h)
    people = h.seed['people']
    second = h.command(ROLE, 'availability.record', {**values, 'person_id': people[1]})['record']
    omitted = h.command(ROLE, 'availability.record', {**values, 'person_id': people[2]})['record']
    data = workbook({'Changes': {
        'A1': 'Staff number', 'B1': 'Leave type', 'C1': 'From', 'D1': 'Until', 'E1': 'Action', 'F1': 'New until',
        'A2': '00124', 'B2': line['leave_type'], 'C2': line['first'], 'D2': line['last'], 'E2': 'Withdraw',
        'A5': '00123', 'B5': line['leave_type'], 'C5': line['first'], 'D5': line['last'], 'E5': 'Amend',
        'F5': '2027-04-05',
    }})
    context, page = sign_in(browser, live_server, ROLE, route=ROUTE)
    try:
        main, _ = open_sheet(page, 'Leave & availability')
        main.get_by_role('button', name='Leave changes from Excel').click()
        dialog = page.get_by_role('dialog', name='Leave changes from Excel')
        dialog.get_by_label('Choose a file').and_(page.locator('input[type="file"]')).set_input_files({
            'name': 'Changes.xlsx', 'mimeType': 'application/octet-stream', 'buffer': data})
        expect(dialog.get_by_role('status')).to_contain_text('2 rows')
        dialog.get_by_role('button', name='Review changes').click()
        panel = page.locator('.dock-panel.bulk-panel')
        expect(panel.locator('.bulk-sum')).to_contain_text('2 ready')
        expect(panel).to_contain_text('1 amendment · 1 withdrawal')
        expect(panel).to_contain_text('00123')
        expect(panel).not_to_contain_text(SECRET)
        panel.get_by_role('button', name=re.compile('^Apply ready rows')).click()
        confirm = panel.get_by_role('button', name='Confirm apply 2?')
        expect(confirm).to_be_visible()
        assert len(active_leave(h, people)) == 3
        confirm.click()
        expect(panel.get_by_role('heading', name='Results', exact=True)).to_be_visible()
        after = {row['id']: row for row in active_leave(h, people)}
        assert set(after) == {first['id'], omitted['id']}
        assert after[first['id']]['end'].startswith('2027-04-05T22:00')
        panel.get_by_role('button', name='Undo the whole change').click()
        expect(page.locator('#toast-tray')).to_contain_text(re.compile('Undone|undone'))
        restored = {row['id']: row for row in active_leave(h, people)}
        assert set(restored) == {first['id'], second['id'], omitted['id']}
        assert restored[first['id']]['end'] == first['end']
    finally:
        context.close()
