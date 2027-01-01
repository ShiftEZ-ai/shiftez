"""Requests file intake uses the normal bulk preview, command and whole-batch Undo."""
import re

import pytest
from playwright.sync_api import expect

from packages.contracts import schemas as s
from .test_browser import browser, live_server, sign_in  # noqa: F401
from .test_browser_requests import PHONE
from .test_request_import import HEADER, MEETING, PRIVATE, WEEKLY, WISH, upload
from .test_score_check_parser import workbook

pytestmark = pytest.mark.browser


def choose_file(panel, data, name='requests.csv'):
    panel.locator('input[type=file]').set_input_files({
        'name': name, 'mimeType': 'application/octet-stream', 'buffer': data})


def open_import(page):
    page.get_by_role('button', name='Import requests', exact=True).click()
    return page.get_by_role('region', name='Import requests', exact=True)


def bulk_response(response):
    req = response.request
    return req.url.endswith('/api/commands') and req.method == 'POST' and req.post_data_json['kind'] == 'bulk.apply'


@pytest.mark.parametrize(('role', 'viewport'), [('staff', PHONE), ('approver', None)])
def test_file_intake_is_for_desktop_submitters_only(browser, live_server, role, viewport):
    context, page = sign_in(browser, live_server, role, viewport, route='requests?import=excel')
    try:
        expect(page).not_to_have_url(re.compile('import=excel'))
        expect(page.get_by_role('button', name='Import requests', exact=True)).to_have_count(0)
        expect(page.get_by_role('region', name='Import requests', exact=True)).to_have_count(0)
    finally:
        context.close()


def test_select_only_reviewed_rows_then_preview_submit_and_undo(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'staff', route='requests?import=excel')
    try:
        panel = page.get_by_role('region', name='Import requests', exact=True)
        expect(panel).to_be_visible()
        expect(page).not_to_have_url(re.compile('import=excel'))
        with page.expect_download() as template:
            panel.get_by_role('button', name='Download CSV template').click()
        assert template.value.path().read_text(encoding='utf-8-sig').splitlines() == [HEADER]
        panel.get_by_text('How to fill in the file').click()
        for kind in s.REQUEST_FILE_KINDS:
            expect(panel.locator('details')).to_contain_text(kind)
        panel.get_by_text('How to fill in the file').click()

        # Invalid and repeated entries never get a selection control.
        another = WISH.replace('2035-01-05', '2035-01-15')
        csv = '\n'.join([HEADER, MEETING, another, WISH, WEEKLY, another, MEETING.replace('10:00', 'bad')])
        choose_file(panel, csv.encode())
        skipped = panel.get_by_role('table', name='Skipped rows')
        expect(skipped.get_by_text('Repeated row in this file.')).to_have_count(2)
        expect(panel.get_by_role('checkbox')).to_have_count(0)
        panel.get_by_role('button', name='Show matched (3)').press('Enter')
        expect(panel.get_by_role('checkbox')).to_have_count(3)
        preview = panel.get_by_role('button', name='Preview', exact=True)
        expect(preview).to_be_disabled()
        panel.get_by_role('checkbox', name='Row 4').press('Space')
        expect(panel.locator('textarea')).to_have_count(0)
        panel.get_by_role('checkbox', name='Row 2').check()
        reason = panel.get_by_label('Private reason for row 2')
        reason.fill('   ')
        preview.click()
        expect(reason).to_be_focused()
        reason.fill(PRIVATE)
        expect(reason).to_have_attribute('data-private', '')
        assert not panel.evaluate("""async element => {
          const dom = await window.importBundle('dom.js');
          return dom.typedWords([element]).length;
        }""")
        page.evaluate("""() => {
          window.batchEvents = [];
          for (const event of ['rota-save-pending','rota-saving','rota-saved','rota-save-settled'])
            window.addEventListener(event, e => {
              if (e.detail.kind === 'bulk.apply') window.batchEvents.push([event, e.detail]);
            });
        }""")
        with page.expect_response('**/api/commands/preview') as checked:
            preview.click()
        data = checked.value.request.post_data_json['payload']
        assert [row['row'] for row in data['request_import']] == [2, 4]
        assert [item['item_kind'] for item in data['items']] == ['request.create', 'wish.create']
        assert [item['payload'].get('private_reason') for item in data['items']] == [PRIVATE, None]
        expect(panel.get_by_role('heading', name='Preview — nothing saved yet')).to_be_visible()
        expect(panel).not_to_contain_text(PRIVATE)
        expect(panel.locator('textarea')).to_have_count(0)
        expect(panel.locator('tbody').first).to_contain_text('Row 4')
        expect(panel.locator('tbody').first).not_to_contain_text('Row 5')
        assert all(r['item'] for r in upload(h, MEETING, WISH)['rows'])
        with page.expect_response(bulk_response) as submitted:
            panel.get_by_role('button', name='Submit 2', exact=True).click()
        sent = submitted.value.request.post_data_json
        assert sent['expected_fingerprint'] == checked.value.json()['source_fingerprint']
        assert sent['payload']['items'] == data['items']
        assert [r['result'] for r in submitted.value.json()['items']] == ['waiting', 'changed']
        expect(panel.get_by_role('heading', name='Results', exact=True)).to_be_visible()
        expect(panel.get_by_role('link', name='Audit entry')).to_have_count(0)
        assert page.evaluate("window.batchEvents.some(([name]) => name === 'rota-saved')")
        assert not page.evaluate("""secret => JSON.stringify([window.batchEvents,localStorage,sessionStorage])
                                  .includes(secret)""", PRIVATE)
        with page.expect_response(bulk_response) as undone:
            panel.get_by_role('button', name='Undo the whole change').click()
        assert undone.value.ok
        expect(panel).to_have_count(0)
        # Undo withdraws the entries. Re-import cannot circumvent this decision.
        reviewed = upload(h, MEETING, WISH, WEEKLY)['rows']
        assert [bool(r['problem']) for r in reviewed] == [True, True, False]
    finally:
        context.close()


def test_correct_headers_then_recheck_a_stale_weekly_proposal(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'staff', route='requests', color_scheme='dark')
    try:
        page.evaluate("document.documentElement.dir = 'rtl'")
        panel = open_import(page)
        headers = ['Worker', *s.REQUEST_FILE_COLUMNS[1:]]
        cells = {f'{letter}{i}': value for i, values in [(1, headers), (7, WEEKLY.split(','))]
                 for letter, value in zip('ABCDEFGH', values, strict=True)}
        choose_file(panel, workbook({'Requests': cells}), 'requests.xlsx')
        check = panel.get_by_role('button', name='Check columns')
        expect(check).to_be_disabled()
        first = panel.get_by_label('Column A', exact=True)
        first.select_option('Kind')
        expect(check).to_be_disabled()
        first.select_option('Person')
        check.click()
        panel.get_by_role('checkbox', name='Row 7').check()
        expect(panel.locator('textarea')).to_have_count(0)
        panel.get_by_role('button', name='Preview', exact=True).click()
        submit = panel.get_by_role('button', name='Submit 1', exact=True)
        expect(submit).to_be_enabled()
        normal = upload(h, WEEKLY)['rows'][0]['item']['payload']
        normal.pop('import_row_no')
        h.command('staff', 'availability_pattern.propose', normal)
        with page.expect_response(bulk_response) as stale:
            submit.click()
        assert stale.value.json()['error']['code'] == 'STALE_PREVIEW'
        expect(submit).to_be_disabled()
        panel.get_by_role('button', name=re.compile('Review file again')).click()
        expect(panel.get_by_role('table', name='Skipped rows')).to_contain_text('previously submitted')
        expect(panel.get_by_role('checkbox')).to_have_count(0)
        choose_file(panel, (HEADER + '\n' + WISH).replace(',', '\t').encode(), 'wish.tsv')
        expect(panel.get_by_role('checkbox', name='Row 2')).not_to_be_checked()
        expect(panel.get_by_role('button', name='Preview', exact=True)).to_be_disabled()
    finally:
        context.close()


def test_preview_problem_keeps_the_selection_editable_and_prevents_partial_apply(browser, live_server):
    context, page = sign_in(browser, live_server, 'staff', route='requests')
    try:
        panel = open_import(page)
        choose_file(panel, '\n'.join([HEADER, WISH, WISH.replace('prefer_off', 'prefer_on')]).encode())
        for n in (2, 3):
            panel.get_by_role('checkbox', name=f'Row {n}').check()
        preview = panel.get_by_role('button', name='Preview', exact=True)
        preview.click()
        expect(panel.get_by_role('table', name='Rows to check')).to_contain_text('preference')
        expect(panel.get_by_role('button', name=re.compile('^Submit'))).to_have_count(0)
        panel.get_by_role('checkbox', name='Row 3').uncheck()
        preview.click()
        expect(panel.get_by_role('button', name='Submit 1', exact=True)).to_be_visible()
    finally:
        context.close()
