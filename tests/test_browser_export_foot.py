"""Print or export: the line beside Save says only what the window above does not, and never in a column of single words.
The compiled dialog over a made-up host, without the server."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import browser  # noqa: F401

pytestmark = pytest.mark.browser

ASSETS = Path(__file__).resolve().parents[1] / 'apps/web/public/assets'
MULTIPAGE_ROWS = 60
OPEN = """async rows => {
    const {exportDialog} = await import('/schedule_export.js'), {el} = await import('/dom.js'), days = ['2026-10-04', '2026-10-17'];
    const row = (tag, ...words) => el('tr', {}, ...words.map(w => el(tag, {}, w))), shown = [{id: 's1', day: days[0], endDay: days[0]}];
    exportDialog({views: [], days, rota: true, canShare: false, restore() {}, keep() {}, layouts: {people: true, coverage: true}, publishedSheet() {},
        serverExport: {rota: {source: {kind: 'draft', id: 'w1', revision: 3}, name: 'October rota', starts_on: days[0], ends_on: '2026-10-18', draft: true}, teamRead: true, myPersonId: null, shownShifts: shown, allShifts: shown, screenDays: days},
        draw: async () => [{title: 'Week', period: '4 to 17 October 2026', department: 'Department', status: 'October rota', draft: true, draft_name: 'October rota', check: '', by: 'Coordinator', filters: [],
            view: el('div', {}, el('table', {}, el('thead', {}, row('th', 'Person', 'Sun 4')), el('tbody', {}, ...Array.from({length: rows}, (_, i) => row('td', `Person ${i + 1} Sample`, 'Early'))))), days: {asked: days, shown: days}}]});
}"""
# What each format says that the window above does not ('' : nothing), and what a screen reader is told.
SAID = {'Print / PDF': ('pages · A4 landscape', 'pages'), 'Image (PNG)': ('pages (.zip) · ', 'pages (.zip) · '), 'Data (CSV)': ('60 rows', '60 rows'),
        'Web page (HTML)': ('', 'One web page, opens offline in any browser'), 'Excel (.xlsx)': ('', '1 sheet · Whole rota · Sun 4 Oct – Sat 17 Oct 2026')}


def _serve_export_assets(page, client_modules):
    def file(route):
        name = route.request.url.removeprefix('http://export.test/')
        path = client_modules / name if name.endswith('.js') else ASSETS / name  # its font too: the buttons are as wide as in the app
        if not name:
            route.fulfill(content_type='text/html', body='<!doctype html><html lang="en"><link rel="stylesheet" href="/app.css"><link rel="stylesheet" href="/export_print.css"><body><button>Export</button></body></html>')
        elif path.is_file():
            route.fulfill(path=path)
        else:
            route.fulfill(status=404)

    page.route('http://export.test/**', file)


@pytest.mark.parametrize('width', [1024, 1100, 1440])
def test_the_line_beside_save_is_one_line_and_repeats_nothing(browser, client_modules, width):  # noqa: F811
    context = browser.new_context(viewport={'width': width, 'height': 768})
    page, errors = context.new_page(), []
    page.on('pageerror', lambda e: errors.append(str(e)))
    _serve_export_assets(page, client_modules)
    try:
        page.goto('http://export.test/')
        page.evaluate(OPEN, MULTIPAGE_ROWS)
        page.evaluate('document.fonts.ready')
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        status, foot, action = dialog.get_by_role('status'), dialog.locator('.export-actions'), dialog.locator('.export-actions > .primary')
        for name, (seen, told) in SAID.items():
            dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name=name, exact=True).click()
            expect(status).to_contain_text(told)
            expect(action).to_be_enabled()
            at = foot.evaluate("""n => {const s = n.querySelector('.export-summary'), b = s.getBoundingClientRect(), quiet = s.querySelector(':scope > .sr-only'), all = n.getBoundingClientRect();
                return {quiet: !!quiet && s.childElementCount === 1, high: b.height, foot: all.height, over: n.scrollWidth - n.clientWidth, line: parseFloat(getComputedStyle(s).fontSize) * 1.8};}""")
            assert at['quiet'] == (not seen) and at['over'] <= 0, (name, at)
            assert at['high'] <= at['line'] and at['foot'] <= (72 if not seen or width == 1440 else 72 + at['line'] + 8), (name, at)  # one row, and a line above it for words
        assert not errors, errors
    finally:
        context.close()


def test_multipage_png_defaults_to_all_pages_zip_and_single_page_stays_png(browser, client_modules):  # noqa: F811
    context = browser.new_context(viewport={'width': 1440, 'height': 900})
    page, errors = context.new_page(), []
    page.on('pageerror', lambda e: errors.append(str(e)))
    _serve_export_assets(page, client_modules)
    try:
        page.goto('http://export.test/')
        page.evaluate(OPEN, MULTIPAGE_ROWS)
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        status = dialog.get_by_role('status')
        dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
        expect(dialog.locator('.export-page').nth(1)).to_be_attached()
        pick = dialog.get_by_label('Page to save', exact=True)
        expect(pick.locator('option').first).to_have_text('All pages (.zip)')
        expect(pick).to_have_value('all')
        expect(dialog.get_by_role('button', name='Save images (.zip)', exact=True)).to_be_enabled()
        expect(status).to_contain_text('pages (.zip) · ')
        # Switching to one page stays one click away and reverts button and summary to PNG.
        pick.select_option('1')
        expect(dialog.get_by_role('button', name='Save PNG', exact=True)).to_be_enabled()
        expect(status).to_contain_text('Page 1 of ')
        expect(status).not_to_contain_text('.zip')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
        # A single-page sheet hides Page to save and defaults to PNG.
        page.evaluate(OPEN, 3)
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        status = dialog.get_by_role('status')
        expect(dialog.locator('.export-page')).to_have_count(1)
        expect(dialog.get_by_label('Page to save', exact=True)).to_have_count(0)
        expect(dialog.get_by_role('button', name='Save PNG', exact=True)).to_be_enabled()
        expect(status).to_contain_text('1 page · ')
        expect(status).not_to_contain_text('.zip')
        assert not errors, errors
    finally:
        context.close()
