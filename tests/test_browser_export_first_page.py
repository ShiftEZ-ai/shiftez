"""Print or export: page 1 is there to read while the pages after it are still being laid out. The compiled dialog in a
page of its own over a made-up host, without the server; the steps between the pages are held and let go by the test."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import browser  # noqa: F401

pytestmark = pytest.mark.browser

ASSETS = Path(__file__).resolve().parents[1] / 'apps/web/public/assets'
# A list of 150 people, in its order. Every look at the clock is a frame later, so each step waits for the browser first;
# once a page is shown `held` keeps those waits. The sign that comes after 200 ms of any drawing stays away: page 1 has it at once.
OPEN = """async () => {
    const {exportDialog} = await import('/schedule_export.js'), {el} = await import('/dom.js');
    const later = window.setTimeout, started = performance.now(); let frames = 0; window.held = [];
    performance.now = () => started + 20 * frames++;
    window.setTimeout = (run, ms, ...rest) => ms === 200 ? 0 : !ms && window.holding && document.querySelector('.export-preview .export-page') ? (window.held.push(run), 0) : later(run, ms, ...rest);
    window.letGo = () => {window.holding = false; window.held.splice(0).forEach(run => run());};
    const row = (tag, ...words) => el('tr', {}, ...words.map(w => el(tag, {}, w)));
    window.open = () => {window.holding = true; exportDialog({views: [], days: ['2026-10-05', '2026-10-05'], rota: false, canShare: false, restore() {}, keep() {},
        draw: async () => [{title: 'People', period: 'Monday', department: 'Department', status: 'Published', draft: false, by: 'Coordinator', filters: [],
            view: el('div', {}, el('table', {}, el('thead', {}, row('th', 'Person', 'Mon 5')), el('tbody', {}, ...Array.from({length: 150}, (_, i) => row('td', `Person ${i + 1} Sample`, 'Early'))))),
            days: {asked: ['2026-10-05'], shown: ['2026-10-05']}}]});};
    window.open();
}"""


def test_page_1_is_shown_while_the_others_are_laid_out_and_closing_the_window_ends_them(browser, client_modules):  # noqa: F811
    context = browser.new_context(viewport={'width': 1440, 'height': 900})
    page, errors = context.new_page(), []
    page.on('pageerror', lambda e: errors.append(str(e)))

    def file(route):
        name = route.request.url.rsplit('/', 1)[-1]
        path = client_modules / name if name.endswith('.js') else ASSETS / name
        if not name:
            route.fulfill(content_type='text/html', body='<!doctype html><html lang="en"><link rel="stylesheet" href="/app.css"><link rel="stylesheet" href="/export_print.css"><body><button>Export</button></body></html>')
        elif path.is_file():
            route.fulfill(path=path)
        else:
            route.fulfill(status=404)

    page.route('http://export.test/**', file)
    try:
        page.goto('http://export.test/')
        page.evaluate(OPEN)
        dialog = page.get_by_role('dialog', name='Print or export', exact=True)
        preview, pages, action = dialog.locator('.export-preview'), dialog.locator('.export-page'), dialog.get_by_role('button', name='Print…', exact=True)
        expect(pages).to_have_count(1)
        expect(pages).to_contain_text('Person 1 Sample')
        # It is said to be at work, and nothing can be printed yet.
        expect(preview).to_have_attribute('aria-busy', 'true')
        expect(dialog.locator('#export-summary')).to_have_text('Laying out the pages…')
        expect(action).to_be_disabled()
        page.evaluate('window.letGo()')
        expect(action).to_be_enabled()
        expect(preview).not_to_have_attribute('aria-busy', 'true')
        count = pages.count()
        assert count > 2
        expect(dialog.locator('#export-summary')).to_have_text(f'{count} pages · A4 landscape')
        assert pages.locator('.export-page-num').all_text_contents() == [f'Page {i + 1} of {count}' for i in range(count)]
        assert preview.locator('tbody td:first-child').all_text_contents() == [f'Person {i + 1} Sample' for i in range(150)]

        # Switching format reuses the same rows. Hold the first layout step, before even the new page 1
        # or the delayed busy indicator can replace the old, fully visible print preview.
        page.evaluate("window.holding = true; window.previous = document.querySelector('.export-preview .export-doc')")
        dialog.get_by_role('radio', name='Image (PNG)', exact=True).click()
        page.wait_for_function('() => window.held.length > 0')
        assert page.evaluate('window.previous.isConnected')
        save = dialog.get_by_role('button', name='Save images (.zip)', exact=True)
        expect(save).to_be_disabled()
        page.evaluate('window.letGo()')
        expect(save).to_be_enabled()
        assert page.evaluate('!window.previous.isConnected')

        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        page.evaluate('window.open()')
        expect(pages).to_have_count(1)
        page.evaluate("window.begun = document.querySelector('.export-doc')")
        page.keyboard.press('Escape')  # the window answers meanwhile
        expect(dialog).to_have_count(0)
        assert page.evaluate("""async () => {window.letGo(); for (let i = 0; i < 20; i++) await new Promise(done => requestAnimationFrame(done));
            return [window.begun.children.length, document.querySelectorAll('.export-offscreen').length];}""") == [1, 0]
        assert not errors, errors
    finally:
        context.close()
